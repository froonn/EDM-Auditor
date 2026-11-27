import { LoaderCircle, RefreshCw, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router";

import type { JobItem } from "@/api/types";
import { StatusBadge } from "@/components/badges";
import { ErrorAlert } from "@/components/ErrorAlert";
import { Button } from "@/components/ui/button";
import { isActiveJobStatus, useCancelJob, useRetryJob } from "@/features/queries";
import { useI18n } from "@/i18n";

interface JobProgressCardProps {
  job: JobItem;
  /** Optional custom heading instead of the job type + target title. */
  title?: string;
  /** Called when a user clicks Retry and a new job is enqueued. */
  onRetried?: (newJob: JobItem) => void;
  /** Show direct link to target / result when finished. */
  showTargetLink?: boolean;
}

/**
 * Live progress card for a background job with determinate progress bar, stage message,
 * rate-limit wait status, cooperative cancellation, and retry action.
 */
export function JobProgressCard({
  job,
  title,
  onRetried,
  showTargetLink = true,
}: JobProgressCardProps) {
  const { t, tOptional } = useI18n();
  const cancel = useCancelJob();
  const retry = useRetryJob();
  const active = isActiveJobStatus(job.status);

  const [elapsedSeconds, setElapsedSeconds] = useState(() => elapsedFor(job));
  useEffect(() => {
    setElapsedSeconds(elapsedFor(job));
    if (!active) return;
    const timer = window.setInterval(() => setElapsedSeconds(elapsedFor(job)), 1000);
    return () => window.clearInterval(timer);
  }, [job.started_at, job.created_at, job.finished_at, active]);

  const stageLabel = tOptional(`jobs.stage.${job.stage}`) ?? job.stage;
  const typeLabel = tOptional(`jobs.type.${job.job_type}`) ?? job.job_type;
  const heading = title ?? `${typeLabel}: ${job.target_title}`;
  const determinate = job.progress_total > 0 && job.progress_percent !== null;
  const percent = determinate ? job.progress_percent! : job.status === "completed" ? 100 : null;

  const reportId =
    typeof job.result?.report_id === "number" ? job.result.report_id : undefined;

  const toneClass =
    job.status === "failed"
      ? "border-destructive/40 bg-danger-muted/40"
      : job.status === "cancelled"
        ? "border-warning/40 bg-warning-muted/40"
        : job.status === "completed"
          ? "border-success/40 bg-success-muted/40"
          : "border-primary/30 bg-accent";

  return (
    <div role="status" aria-live="polite" className={`overflow-hidden rounded-lg border ${toneClass}`}>
      <div className="space-y-2 px-4 py-3 text-sm">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {active && <LoaderCircle aria-hidden className="size-4 shrink-0 animate-spin text-primary" />}
          <p className="font-medium">{heading}</p>
          <StatusBadge kind="job" status={job.status} />
          <span className="text-xs text-muted-foreground tabular-nums">
            {t("operation.elapsed", { seconds: elapsedSeconds })}
          </span>
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {job.can_cancel && (
              <Button
                variant="outline"
                size="sm"
                disabled={cancel.isPending || job.cancel_requested}
                onClick={() => cancel.mutate(job.id)}
              >
                <XCircle aria-hidden className="size-3.5" />
                {job.cancel_requested || cancel.isPending ? t("jobs.cancelling") : t("jobs.cancel")}
              </Button>
            )}
            {job.can_retry && (
              <Button
                variant="outline"
                size="sm"
                disabled={retry.isPending}
                onClick={() =>
                  retry.mutate(
                    {
                      jobId: job.id,
                      only_failed: job.job_type === "legal_act_extract" ? true : undefined,
                    },
                    { onSuccess: (next) => onRetried?.(next) },
                  )
                }
              >
                <RefreshCw aria-hidden className="size-3.5" />
                {job.job_type === "legal_act_extract" ? t("jobs.resumePartial") : t("jobs.retry")}
              </Button>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>
            {stageLabel}
            {job.stage_message ? ` — ${job.stage_message}` : ""}
          </span>
          {determinate && (
            <span className="font-medium text-foreground tabular-nums">
              {t("jobs.progressSteps", {
                current: job.progress_current,
                total: job.progress_total,
                percent: percent ?? 0,
              })}
            </span>
          )}
        </div>

        {active && <p className="text-xs text-muted-foreground">{t("jobs.backgroundHint")}</p>}

        {job.status === "failed" && (job.error_code || job.error_message) && (
          <p role="alert" className="text-xs text-destructive">
            {job.error_code ? (tOptional(`error.${job.error_code}`) ?? job.error_message ?? job.error_code) : job.error_message}
          </p>
        )}

        {job.status === "completed" && showTargetLink && (
          <div className="flex flex-wrap items-center gap-3 text-xs">
            {job.job_type === "legal_act_extract" && (
              <>
                <span className="text-success">
                  {t("jobs.completedLegalAct", {
                    accepted: Number(job.result?.rules_accepted ?? 0),
                    rejected: Number(job.result?.rules_rejected ?? 0),
                  })}
                </span>
                <Link to={`/legal-acts/${job.target_id}`} className="font-medium text-primary underline">
                  {t("jobs.openLegalAct")}
                </Link>
              </>
            )}
            {job.job_type === "document_audit" && (
              <>
                <span className="text-success">
                  {t("jobs.completedAudit", {
                    findings: Number(job.result?.total_findings ?? 0),
                  })}
                </span>
                <Link
                  to={
                    reportId
                      ? `/documents/${job.target_id}/audit?report=${reportId}`
                      : `/documents/${job.target_id}/audit`
                  }
                  className="font-medium text-primary underline"
                >
                  {t("jobs.openReport")}
                </Link>
              </>
            )}
          </div>
        )}

        {cancel.isError && <ErrorAlert error={cancel.error} />}
        {retry.isError && <ErrorAlert error={retry.error} />}
      </div>

      {active && (
        <div
          role="progressbar"
          aria-valuenow={percent ?? undefined}
          aria-valuemin={0}
          aria-valuemax={100}
          className="h-1.5 bg-primary/15"
        >
          {percent !== null ? (
            <div
              className="h-full bg-primary transition-[width] duration-300"
              style={{ width: `${Math.max(3, percent)}%` }}
            />
          ) : (
            <div className="h-full w-1/3 animate-[indeterminate_1.4s_ease-in-out_infinite] bg-primary motion-reduce:animate-none" />
          )}
        </div>
      )}
    </div>
  );
}

function elapsedFor(job: JobItem): number {
  const startMs = Date.parse(job.started_at ?? job.created_at);
  if (Number.isNaN(startMs)) return 0;
  const endMs = job.finished_at ? Date.parse(job.finished_at) : Date.now();
  return Math.max(0, Math.floor((endMs - startMs) / 1000));
}
