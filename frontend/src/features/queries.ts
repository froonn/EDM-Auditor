import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";

import { api, type PageRequest } from "@/api/endpoints";
import { useAuth } from "@/auth/AuthProvider";
import { useI18n } from "@/i18n";
import type { AuditSelection, DocumentDetail, JobItem, JobTargetType } from "@/api/types";

export const queryKeys = {
  documents: (page: PageRequest & { status?: string }) => ["documents", page] as const,
  allDocuments: ["documents"] as const,
  document: (id: number) => ["document", id] as const,
  report: (documentId: number, reportId: number | undefined) => ["report", documentId, reportId ?? "latest"] as const,
  documentReports: (documentId: number) => ["report", documentId] as const,
  reportHistory: (documentId: number) => ["reports", documentId] as const,
  resolutions: (reportId: number) => ["reportResolutions", reportId] as const,
  documentTypes: ["documentTypes"] as const,
  legalActs: ["legalActs", "all"] as const,
  allLegalActs: ["legalActs"] as const,
  legalActPage: (request: object) => ["legalActs", "page", request] as const,
  legalAct: (id: number) => ["legalAct", id] as const,
  anyLegalAct: ["legalAct"] as const,
  diagnostics: (id: number) => ["legalAct", id, "diagnostics"] as const,
  activeRules: ["rules", "active"] as const,
  legalActRules: (legalActId: number) => ["rules", "legalAct", legalActId] as const,
  /** Under "rules", so every catalog change refreshes it too. */
  rule: (id: number) => ["rules", "one", id] as const,
  anyRules: ["rules"] as const,
  rulePage: (request: object) => ["rules", "page", request] as const,
  catalog: ["documentTypes", "catalog"] as const,
  suggestions: ["documentTypeSuggestions"] as const,
  users: (request: object) => ["users", request] as const,
  allUsers: ["users"] as const,
  groups: (kind?: string) => ["groups", kind ?? "all"] as const,
  allGroups: ["groups"] as const,
  permissionsCatalog: ["permissions"] as const,
  authAuditLog: (request: object) => ["authAuditLog", request] as const,
  jobs: (request: object) => ["jobs", request] as const,
  allJobs: ["jobs"] as const,
  activeJobs: ["jobs", "active"] as const,
  job: (id: number) => ["jobs", "one", id] as const,
  targetActiveJobs: (targetType: JobTargetType, targetId: number) =>
    ["jobs", "target", targetType, targetId] as const,
};

export function isActiveJobStatus(status: string | undefined): boolean {
  return status === "queued" || status === "running";
}

/**
 * Legal acts, rules and document types depend on each other: an upload adds rules and may add
 * type suggestions, a deleted act removes its rules. Every change refreshes all of them.
 */
export function invalidateCatalog(queryClient: QueryClient) {
  return Promise.all(
    [queryKeys.allLegalActs, queryKeys.anyLegalAct, queryKeys.anyRules, queryKeys.documentTypes, queryKeys.suggestions].map(
      (queryKey) => queryClient.invalidateQueries({ queryKey }),
    ),
  );
}

/** How often a document that is being audited is checked again. */
const PROCESSING_POLL_MS = 5000;

export function invalidateDocument(queryClient: QueryClient, documentId: number) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: queryKeys.allDocuments }),
    queryClient.invalidateQueries({ queryKey: queryKeys.document(documentId) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.documentReports(documentId) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.reportHistory(documentId) }),
  ]);
}

/**
 * The document with its text. While it has the `processing` status, it is checked every few seconds
 * so that a report finished by another tab or before a page reload shows up by itself.
 */
export function useDocument(id: number) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: queryKeys.document(id),
    queryFn: ({ signal }) => api.documents.get(id, signal),
    refetchInterval: (state) => (state.state.data?.status === "processing" ? PROCESSING_POLL_MS : false),
  });
  const status = query.data?.status;
  const previous = useRef(status);
  useEffect(() => {
    if (previous.current === "processing" && status !== "processing") void invalidateDocument(queryClient, id);
    previous.current = status;
  }, [id, queryClient, status]);
  return query;
}

/**
 * The catalog with deactivated types: rules and acts may still refer to them. `data` holds only the
 * active types, which are the ones a person may choose; `typeName` names deactivated ones as such.
 */
export function useDocumentTypes() {
  const { t } = useI18n();
  const query = useQuery({
    queryKey: queryKeys.catalog,
    queryFn: ({ signal }) => api.documentTypes.listAll(signal),
    staleTime: 60_000,
  });
  const active = useMemo(() => query.data?.filter((item) => item.is_active), [query.data]);
  const byCode = useMemo(() => new Map((query.data ?? []).map((item) => [item.code, item])), [query.data]);
  const typeName = (code: string) => {
    const type = byCode.get(code);
    if (!type) return code;
    return type.is_active ? type.name : `${type.name} (${t("types.inactiveShort")})`;
  };
  const isInactive = (code: string) => byCode.get(code)?.is_active === false;
  return { ...query, data: active, typeName, isInactive };
}

/** Starts an audit. It calls the models, so it is never retried automatically. */
export function useRunAudit(document: Pick<DocumentDetail, "id">) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (selection: AuditSelection | undefined) => api.documents.audit(document.id, selection),
    onSettled: () => {
      void invalidateDocument(queryClient, document.id);
      void queryClient.invalidateQueries({ queryKey: queryKeys.allJobs });
    },
  });
}

/** Active background jobs visible to the signed-in user (drives header badge and live tables). */
export function useActiveJobs() {
  const { can } = useAuth();
  const enabled = can("reports.read") || can("legal_acts.read") || can("audit.run");
  return useQuery({
    queryKey: queryKeys.activeJobs,
    queryFn: ({ signal }) => api.jobs.list({ limit: 50, offset: 0, active_only: true }, signal),
    enabled,
    refetchInterval: (state) => ((state.state.data?.total ?? 0) > 0 ? 3000 : 15_000),
  });
}

/** Find an active background job currently running for a specific document or legal act. */
export function useTargetActiveJob(targetType: JobTargetType, targetId: number, enabled = true) {
  return useQuery({
    queryKey: queryKeys.targetActiveJobs(targetType, targetId),
    queryFn: async ({ signal }) => {
      const result = await api.jobs.list(
        { limit: 1, offset: 0, active_only: true, target_type: targetType, target_id: targetId },
        signal,
      );
      return result.items[0] ?? null;
    },
    enabled,
    refetchInterval: (state) => (state.state.data ? 3000 : false),
  });
}

/**
 * Live tracker for a single background job.
 * Uses SSE (`/api/jobs/{id}/events`) when supported by the browser and automatically falls back
 * to polling (`GET /api/jobs/{id}` every 2s) if SSE drops or is unavailable (e.g. in jsdom tests).
 */
export function useJobStream(
  jobId: number | null,
  options?: {
    initialJob?: JobItem | null;
    onTerminal?: (job: JobItem) => void;
    onComplete?: (job: JobItem) => void;
  },
) {
  const queryClient = useQueryClient();
  const [sseConnected, setSseConnected] = useState(false);
  const terminalNotifiedFor = useRef<number | null>(null);
  const lastProgress = useRef<number | null>(null);
  const onTerminalRef = useRef(options?.onTerminal);
  const onCompleteRef = useRef(options?.onComplete);
  onTerminalRef.current = options?.onTerminal;
  onCompleteRef.current = options?.onComplete;

  const query = useQuery({
    queryKey: jobId !== null ? queryKeys.job(jobId) : ["jobs", "none"],
    queryFn: ({ signal }) => api.jobs.get(jobId!, signal),
    enabled: jobId !== null,
    initialData: options?.initialJob ?? undefined,
    refetchInterval: (state) => {
      const status = state.state.data?.status;
      if (jobId === null) return false;
      if (status && !isActiveJobStatus(status)) return false;
      return sseConnected ? false : 2000;
    },
  });

  const job = query.data ?? null;
  const active = job === null || isActiveJobStatus(job.status);

  useEffect(() => {
    if (jobId === null || !active || typeof EventSource === "undefined") {
      setSseConnected(false);
      return;
    }
    let closed = false;
    const source = new EventSource(api.jobs.eventsUrl(jobId), { withCredentials: true });
    source.onopen = () => {
      if (!closed) setSseConnected(true);
    };
    const handleJobEvent = (event: MessageEvent<string>) => {
      if (closed) return;
      try {
        const parsed = JSON.parse(event.data) as JobItem;
        queryClient.setQueryData(queryKeys.job(jobId), parsed);
        if (!isActiveJobStatus(parsed.status)) {
          source.close();
          setSseConnected(false);
        }
      } catch {
        // Ignore malformed SSE frames and let polling/reconnect recover.
      }
    };
    source.addEventListener("job", handleJobEvent as EventListener);
    source.onerror = () => {
      if (!closed) {
        setSseConnected(false);
        source.close();
      }
    };
    return () => {
      closed = true;
      setSseConnected(false);
      source.close();
    };
  }, [jobId, active, queryClient]);

  // Refresh legal act diagnostics live as chunks advance, and refresh resources on completion.
  useEffect(() => {
    if (!job) return;
    if (
      job.target_type === "legal_act" &&
      lastProgress.current !== null &&
      job.progress_current > lastProgress.current
    ) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.legalAct(job.target_id) });
      void queryClient.invalidateQueries({ queryKey: queryKeys.diagnostics(job.target_id) });
      void queryClient.invalidateQueries({ queryKey: queryKeys.legalActRules(job.target_id) });
    }
    lastProgress.current = job.progress_current;

    if (!isActiveJobStatus(job.status) && terminalNotifiedFor.current !== job.id) {
      terminalNotifiedFor.current = job.id;
      void queryClient.invalidateQueries({ queryKey: queryKeys.allJobs });
      if (job.target_type === "legal_act") {
        void invalidateCatalog(queryClient);
      } else if (job.target_type === "document") {
        void invalidateDocument(queryClient, job.target_id);
      }
      onTerminalRef.current?.(job);
      if (job.status === "completed") {
        onCompleteRef.current?.(job);
      }
    }
  }, [job, queryClient]);

  return query;
}

export function useCancelJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: number) => api.jobs.cancel(jobId),
    onSuccess: (updated) => {
      queryClient.setQueryData(queryKeys.job(updated.id), updated);
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.allJobs });
    },
  });
}

export function useRetryJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ jobId, only_failed }: { jobId: number; only_failed?: boolean }) =>
      api.jobs.retry(jobId, only_failed !== undefined ? { only_failed } : undefined),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.allJobs });
    },
  });
}
