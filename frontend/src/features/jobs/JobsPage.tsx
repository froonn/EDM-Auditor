import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { LoaderCircle, RefreshCw, XCircle } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router";

import { api } from "@/api/endpoints";
import type { JobItem, JobStatus, JobType } from "@/api/types";
import { StatusBadge } from "@/components/badges";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorAlert } from "@/components/ErrorAlert";
import { Button } from "@/components/ui/button";
import { FormField, Select } from "@/components/ui/form";
import { isActiveJobStatus, queryKeys, useCancelJob, useRetryJob } from "@/features/queries";
import { useI18n } from "@/i18n";

const PAGE_SIZE = 20;

export function JobsPage() {
  const { t, tOptional, formatDateTime } = useI18n();
  const [offset, setOffset] = useState(0);
  const [statusFilter, setStatusFilter] = useState<JobStatus | "active" | "">("");
  const [typeFilter, setTypeFilter] = useState<JobType | "">("");

  const cancel = useCancelJob();
  const retry = useRetryJob();

  const request = {
    limit: PAGE_SIZE,
    offset,
    active_only: statusFilter === "active",
    status: statusFilter && statusFilter !== "active" ? statusFilter : ("" as const),
    job_type: typeFilter,
  };

  const jobs = useQuery({
    queryKey: queryKeys.jobs(request),
    queryFn: ({ signal }) => api.jobs.list(request, signal),
    placeholderData: keepPreviousData,
    refetchInterval: (state) => {
      const items = state.state.data?.items ?? [];
      return items.some((item) => isActiveJobStatus(item.status)) ? 2500 : 10_000;
    },
  });

  const targetHref = (job: JobItem): string => {
    if (job.target_type === "legal_act") return `/legal-acts/${job.target_id}`;
    const reportId = typeof job.result?.report_id === "number" ? job.result.report_id : undefined;
    return reportId
      ? `/documents/${job.target_id}/audit?report=${reportId}`
      : `/documents/${job.target_id}/audit`;
  };

  const columns: Column<JobItem>[] = [
    {
      key: "task",
      header: t("jobs.column.task"),
      cell: (job) => (
        <div className="space-y-0.5">
          <Link to={targetHref(job)} className="font-medium text-primary hover:underline">
            {job.target_title || `#${job.target_id}`}
          </Link>
          <p className="text-xs text-muted-foreground">
            {tOptional(`jobs.type.${job.job_type}`) ?? job.job_type}
          </p>
        </div>
      ),
    },
    {
      key: "status",
      header: t("jobs.column.status"),
      cell: (job) => (
        <div className="flex items-center gap-1.5">
          {isActiveJobStatus(job.status) && (
            <LoaderCircle aria-hidden className="size-3.5 animate-spin text-primary" />
          )}
          <StatusBadge kind="job" status={job.status} />
        </div>
      ),
    },
    {
      key: "progress",
      header: t("jobs.column.progress"),
      cell: (job) => {
        const stageText = tOptional(`jobs.stage.${job.stage}`) ?? job.stage;
        const pct = job.progress_percent;
        return (
          <div className="min-w-44 space-y-1">
            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="truncate text-muted-foreground">
                {job.stage_message || stageText}
              </span>
              {job.progress_total > 0 && pct !== null && (
                <span className="shrink-0 font-medium tabular-nums">
                  {job.progress_current}/{job.progress_total} ({pct}%)
                </span>
              )}
            </div>
            {isActiveJobStatus(job.status) && (
              <div className="h-1.5 overflow-hidden rounded-full bg-primary/15">
                {pct !== null ? (
                  <div className="h-full bg-primary transition-[width] duration-300" style={{ width: `${Math.max(4, pct)}%` }} />
                ) : (
                  <div className="h-full w-1/3 animate-[indeterminate_1.4s_ease-in-out_infinite] bg-primary" />
                )}
              </div>
            )}
            {job.status === "failed" && (job.error_code || job.error_message) && (
              <p className="text-xs text-destructive break-words">
                {job.error_code
                  ? (tOptional(`error.${job.error_code}`) ?? job.error_message ?? job.error_code)
                  : job.error_message}
              </p>
            )}
          </div>
        );
      },
    },
    {
      key: "author",
      header: t("jobs.column.author"),
      cell: (job) => job.created_by_username ?? t("common.none"),
    },
    {
      key: "created",
      header: t("jobs.column.created"),
      cell: (job) => formatDateTime(job.created_at),
      className: "whitespace-nowrap",
    },
    {
      key: "actions",
      header: <span className="sr-only">{t("jobs.column.actions")}</span>,
      className: "w-0 whitespace-nowrap",
      cell: (job) => (
        <div className="flex items-center gap-2">
          {job.can_cancel && (
            <Button
              variant="outline"
              size="sm"
              disabled={cancel.isPending || job.cancel_requested}
              onClick={() => cancel.mutate(job.id)}
            >
              <XCircle aria-hidden className="size-3.5" />
              {job.cancel_requested ? t("jobs.cancelling") : t("jobs.cancel")}
            </Button>
          )}
          {job.can_retry && (
            <Button
              variant="outline"
              size="sm"
              disabled={retry.isPending}
              onClick={() =>
                retry.mutate({
                  jobId: job.id,
                  only_failed: job.job_type === "legal_act_extract" ? true : undefined,
                })
              }
            >
              <RefreshCw aria-hidden className="size-3.5" />
              {t("jobs.retry")}
            </Button>
          )}
        </div>
      ),
    },
  ];

  return (
    <section className="space-y-4">
      <div className="space-y-1">
        <h1 className="text-2xl font-semibold">{t("jobs.title")}</h1>
        <p className="max-w-4xl text-muted-foreground">{t("jobs.description")}</p>
      </div>

      <div className="flex flex-wrap items-end gap-3">
        <FormField label={t("jobs.filter.status")} className="w-56">
          <Select
            value={statusFilter}
            onChange={(event) => {
              setStatusFilter(event.target.value as JobStatus | "active" | "");
              setOffset(0);
            }}
          >
            <option value="">{t("common.all")}</option>
            <option value="active">{t("jobs.filter.activeOnly")}</option>
            <option value="queued">{t("status.job.queued")}</option>
            <option value="running">{t("status.job.running")}</option>
            <option value="completed">{t("status.job.completed")}</option>
            <option value="failed">{t("status.job.failed")}</option>
            <option value="cancelled">{t("status.job.cancelled")}</option>
          </Select>
        </FormField>

        <FormField label={t("jobs.filter.type")} className="w-64">
          <Select
            value={typeFilter}
            onChange={(event) => {
              setTypeFilter(event.target.value as JobType | "");
              setOffset(0);
            }}
          >
            <option value="">{t("common.all")}</option>
            <option value="legal_act_extract">{t("jobs.type.legal_act_extract")}</option>
            <option value="document_audit">{t("jobs.type.document_audit")}</option>
            <option value="document_statements_extract">{t("jobs.type.document_statements_extract")}</option>
          </Select>
        </FormField>
      </div>

      {cancel.isError && <ErrorAlert error={cancel.error} />}
      {retry.isError && <ErrorAlert error={retry.error} />}

      {jobs.isError ? (
        <ErrorAlert error={jobs.error} onRetry={() => void jobs.refetch()} retrying={jobs.isFetching} />
      ) : (
        <DataTable
          columns={columns}
          rows={jobs.data?.items}
          rowKey={(job) => job.id}
          isLoading={jobs.isPending}
          emptyText={t("jobs.empty")}
          pagination={
            jobs.data && { limit: PAGE_SIZE, offset, total: jobs.data.total, onOffsetChange: setOffset }
          }
        />
      )}
    </section>
  );
}
