import { Play } from "lucide-react";
import { useState } from "react";
import { useNavigate } from "react-router";

import { ApiError } from "@/api/client";
import { isJobItem, type AuditSelection, type DocumentItem, type JobItem } from "@/api/types";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { ErrorAlert } from "@/components/ErrorAlert";
import { JobProgressCard } from "@/components/JobProgressCard";
import { LongOperation } from "@/components/LongOperation";
import { Button } from "@/components/ui/button";
import {
  isActiveJobStatus,
  useJobStream,
  useRunAudit,
  useTargetActiveJob,
} from "@/features/queries";
import { useI18n } from "@/i18n";

export type AuditRunner = ReturnType<typeof useAuditRunner>;

/**
 * Starts a background audit and streams live progress.
 * Automatically discovers an active audit job on page load (so reload/navigation keeps progress)
 * and navigates to the newly created report when a job launched from this screen finishes.
 */
export function useAuditRunner(document: Pick<DocumentItem, "id" | "status">, selection?: AuditSelection) {
  const navigate = useNavigate();
  const audit = useRunAudit(document);
  const [confirming, setConfirming] = useState(false);
  const [trackedJob, setTrackedJob] = useState<JobItem | null>(null);
  const [attachedJobId, setAttachedJobId] = useState<number | null>(null);
  const [launchedHere, setLaunchedHere] = useState(false);

  const discoveredJob = useTargetActiveJob("document", document.id);
  const effectiveJobId = trackedJob?.id ?? attachedJobId ?? discoveredJob.data?.id ?? null;
  const liveJob = useJobStream(effectiveJobId, {
    initialJob: trackedJob ?? discoveredJob.data ?? undefined,
    onComplete: (completed) => {
      const reportId =
        typeof completed.result?.report_id === "number" ? completed.result.report_id : undefined;
      if (launchedHere && reportId) {
        void navigate(`/documents/${document.id}/audit?report=${reportId}`, { replace: true });
      }
    },
  });
  const activeJob = liveJob.data ?? trackedJob ?? discoveredJob.data ?? null;
  const jobRunning = Boolean(activeJob && isActiveJobStatus(activeJob.status));

  const run = () =>
    audit.mutate(selection, {
      onSuccess: (result) => {
        if (isJobItem(result)) {
          setLaunchedHere(true);
          setTrackedJob(result);
          setAttachedJobId(result.id);
          return;
        }
        void navigate(`/documents/${document.id}/audit?report=${result.report_id}`, { replace: true });
      },
      onError: (error) => {
        if (error instanceof ApiError && error.code === "audit_configuration_required" && !selection) {
          void navigate(`/documents/${document.id}/configure`, { state: { configurationRequired: true } });
        } else if (error instanceof ApiError && error.code === "job_already_running" && error.jobId) {
          setAttachedJobId(error.jobId);
        }
      },
    });
  const start = () => (document.status === "processing" && !jobRunning ? setConfirming(true) : run());
  const redirected =
    audit.error instanceof ApiError && audit.error.code === "audit_configuration_required" && !selection;

  const onRetried = (next: JobItem) => {
    setLaunchedHere(true);
    setTrackedJob(next);
    setAttachedJobId(next.id);
  };

  return {
    audit,
    run,
    start,
    redirected,
    confirming,
    setConfirming,
    activeJob,
    jobRunning,
    onRetried,
  };
}

export function AuditRunButton({
  runner,
  label,
  disabled = false,
}: {
  runner: AuditRunner;
  label?: string;
  disabled?: boolean;
}) {
  const { t } = useI18n();
  return (
    <>
      <Button onClick={runner.start} disabled={disabled || runner.audit.isPending || runner.jobRunning}>
        <Play aria-hidden />
        {label ?? t("audit.run")}
      </Button>
      <ConfirmDialog
        open={runner.confirming}
        onOpenChange={runner.setConfirming}
        title={t("audit.processingConfirmTitle")}
        description={t("audit.processingConfirm")}
        confirmLabel={t("audit.processingConfirmAction")}
        onConfirm={runner.run}
      />
    </>
  );
}

/** The progress or the error of the audit, meant for the full width of the page. */
export function AuditRunStatus({ runner }: { runner: AuditRunner }) {
  const { t } = useI18n();
  const { audit, activeJob } = runner;
  if (audit.isPending) return <LongOperation label={t("audit.running")} />;
  if (activeJob) {
    return (
      <JobProgressCard
        job={activeJob}
        showTargetLink={activeJob.status === "completed"}
        onRetried={runner.onRetried}
      />
    );
  }
  if (audit.isError && !runner.redirected) {
    return <ErrorAlert error={audit.error} onRetry={runner.run} retrying={audit.isPending} />;
  }
  return null;
}
