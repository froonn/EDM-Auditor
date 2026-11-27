import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { JobItem } from "@/api/types";
import { sessionWith } from "@/auth/session";
import { DOCUMENT_TYPES, documentDetail, report } from "@/test/fixtures";
import { json, mockApi, page } from "@/test/fetchMock";
import { renderApp } from "@/test/render";

afterEach(() => vi.unstubAllGlobals());

function makeJob(overrides: Partial<JobItem> = {}): JobItem {
  return {
    id: 101,
    job_type: "legal_act_extract",
    status: "running",
    target_type: "legal_act",
    target_id: 1,
    target_title: "Трудовой кодекс РБ",
    created_by_user_id: 2,
    created_by_username: "lawyer1",
    payload: { only_failed: false },
    result: null,
    progress_current: 12,
    progress_total: 40,
    progress_percent: 30,
    stage: "extracting_chunks",
    stage_message: "Фрагмент 12 из 40",
    cancel_requested: false,
    attempt: 1,
    max_attempts: 3,
    error_code: null,
    error_message: null,
    created_at: "2026-11-27T10:00:00Z",
    started_at: "2026-11-27T10:00:01Z",
    finished_at: null,
    updated_at: "2026-11-27T10:00:15Z",
    can_cancel: true,
    can_retry: false,
    ...overrides,
  };
}

describe("background jobs UI", () => {
  it("shows /jobs page with active badge, progress, cancel, and retry actions", async () => {
    let runningJob = makeJob();
    const failedJob = makeJob({
      id: 102,
      job_type: "document_audit",
      status: "failed",
      target_type: "document",
      target_id: 5,
      target_title: "Контракт Иванова",
      created_by_username: "auditor1",
      progress_current: 2,
      progress_total: 5,
      progress_percent: 40,
      stage: "failed",
      stage_message: "",
      error_code: "model_rate_limited",
      error_message: "Rate limited",
      can_cancel: false,
      can_retry: true,
    });

    const api = mockApi({
      "GET /api/jobs": ({ url }) => {
        if (url.searchParams.get("active_only") === "true") {
          return page(runningJob.status === "running" ? [runningJob] : []);
        }
        return page([runningJob, failedJob]);
      },
      "POST /api/jobs/101/cancel": () => {
        runningJob = { ...runningJob, cancel_requested: true, stage: "cancelling", can_cancel: false };
        return json(runningJob);
      },
      "POST /api/jobs/102/retry": () =>
        json(
          makeJob({
            id: 103,
            job_type: "document_audit",
            status: "queued",
            target_type: "document",
            target_id: 5,
            target_title: "Контракт Иванова",
          }),
          202,
        ),
    });

    renderApp("/jobs");

    expect(await screen.findByText("Трудовой кодекс РБ")).toBeInTheDocument();
    expect(screen.getByText("12/40 (30%)")).toBeInTheDocument();
    expect(screen.getByText("Фрагмент 12 из 40")).toBeInTheDocument();
    expect(screen.getByLabelText("Активных задач: 1")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Отменить" }));
    await waitFor(() =>
      expect(api.calls.some((call) => call.method === "POST" && call.path === "/api/jobs/101/cancel")).toBe(true),
    );

    await userEvent.click(screen.getByRole("button", { name: "Повторить" }));
    await waitFor(() =>
      expect(api.calls.some((call) => call.method === "POST" && call.path === "/api/jobs/102/retry")).toBe(true),
    );
  });

  it("lets employees view /jobs for their own documents in read-only mode", async () => {
    const ownJob = makeJob({
      id: 201,
      job_type: "document_audit",
      status: "running",
      target_type: "document",
      target_id: 7,
      target_title: "Мой договор",
      created_by_username: "auditor1",
      can_cancel: false,
      can_retry: false,
    });
    mockApi({
      "GET /api/jobs": () => page([ownJob]),
    });

    renderApp("/jobs", sessionWith(["documents.upload", "reports.read", "reports.export"]));
    expect(await screen.findByText("Мой договор")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Отменить" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Повторить" })).not.toBeInTheDocument();
  });

  it("tracks a 202 background legal act upload with live JobProgressCard", async () => {
    const job = makeJob({
      id: 301,
      status: "running",
      progress_current: 5,
      progress_total: 20,
      progress_percent: 25,
      stage: "extracting_chunks",
      stage_message: "Фрагмент 5 из 20",
    });

    mockApi({
      "GET /api/document-types": () => json(DOCUMENT_TYPES),
      "GET /api/legal-acts": () => page([]),
      "POST /api/legal-acts/upload": () =>
        json(
          {
            legal_act: {
              id: 1,
              code: "TK-RB",
              title: "Трудовой кодекс РБ",
              number: null,
              source_url: null,
              processing_status: "queued",
              chunks_total: 0,
              chunks_processed: 0,
              rules_accepted: 0,
              rules_rejected: 0,
              document_types: [],
            },
            job,
          },
          202,
        ),
      "GET /api/jobs/301": () => json(job),
    });

    renderApp("/legal-acts");
    await screen.findByText("НПА не загружены.");
    await userEvent.type(screen.getByLabelText(/^Код/), "TK-RB");
    await userEvent.type(screen.getByLabelText("Название"), "Трудовой кодекс РБ");
    await userEvent.upload(screen.getByLabelText("Файл TXT"), new File(["Статья 1."], "tk.txt"));
    await userEvent.click(screen.getByRole("button", { name: "Загрузить и извлечь правила" }));

    expect(await screen.findByText("5 из 20 (25%)")).toBeInTheDocument();
    expect(screen.getByText(/Выполняется в фоне/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Отменить" })).toBeInTheDocument();
  });

  it("tracks a 202 background audit and navigates to the report upon completion", async () => {
    let calls = 0;
    const runningAudit = makeJob({
      id: 401,
      job_type: "document_audit",
      target_type: "document",
      target_id: 1,
      target_title: "remote_work_agreement",
      status: "running",
      progress_current: 1,
      progress_total: 3,
      progress_percent: 33,
      stage: "matching_rules",
      stage_message: "Пакет 1 из 2",
    });
    const completedAudit = makeJob({
      ...runningAudit,
      status: "completed",
      progress_current: 3,
      progress_total: 3,
      progress_percent: 100,
      stage: "completed",
      result: { report_id: 10, document_id: 1, total_findings: 3, status: "audited" },
      can_cancel: false,
    });

    mockApi({
      "GET /api/document-types": () => json(DOCUMENT_TYPES),
      "GET /api/documents/1": () => json(documentDetail()),
      "GET /api/documents/1/report": () => json(report()),
      "GET /api/reports": () => page([]),
      "GET /api/reports/10/resolutions": () => json([]),
      "POST /api/documents/1/audit": () => json(runningAudit, 202),
      "GET /api/jobs/401": () => {
        calls += 1;
        return json(calls >= 1 ? completedAudit : runningAudit);
      },
    });

    renderApp("/documents/1/audit");
    await screen.findByRole("region", { name: "Текст документа" });
    await userEvent.click(screen.getByRole("button", { name: "Повторить аудит" }));

    expect(await screen.findByText(/Аудит завершён: найдено нарушений 3/)).toBeInTheDocument();
  });
});
