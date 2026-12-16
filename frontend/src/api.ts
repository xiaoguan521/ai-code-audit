import type {
  AuditLogEntry,
  AuthUser,
  BatchExportOptionsResponse,
  CatalogProject,
  CodeChangeReportResponse,
  CodeChangeReportType,
  DoctorReport,
  EmailDispatchResult,
  EmailLogEntry,
  GitCredentialItem,
  GitProbeResult,
  LedgerEntry,
  LedgerResponse,
  LiveProgressResponse,
  ModelTestResult,
  OpsConfigResponse,
  OpsRuntimeConfig,
  OverviewResponse,
  OwnerPreviewItem,
  PauseState,
  PromptItem,
  ReportResponse,
  RunDetailResponse,
  RunSummary,
  ScanTask,
  ScheduleResponse,
  SmtpConfig,
  StaleThresholds,
  StorageOverview,
  UserRole,
  IssueTriageStatus,
} from "./types";

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(fn: (() => void) | null) {
  unauthorizedHandler = fn;
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, { credentials: "same-origin", ...init });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      if (err?.error) msg = err.error;
    } catch {
      // ignore
    }
    if (res.status === 401 && url !== "/api/auth/login" && unauthorizedHandler) {
      unauthorizedHandler();
    }
    throw new Error(msg);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => request<{ ok: boolean; auth_required: boolean; has_frontend: boolean }>("/api/health"),
  authStatus: () =>
    request<{ auth_required: boolean; authenticated: boolean; user?: AuthUser | null }>("/api/auth/status"),
  login: (username: string, password: string) =>
    request<{ authenticated: boolean; auth_required: boolean; user: AuthUser }>("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    }),
  logout: () => request<{ authenticated: boolean }>("/api/auth/logout", { method: "POST" }),
  me: () => request<{ user: AuthUser }>("/api/me"),
  updateProfile: (payload: { display_name?: string; email?: string; email_notify?: "batch" | "risk_only" | "off" }) =>
    request<{ user: AuthUser }>("/api/me/profile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  changePassword: (old_password: string, new_password: string) =>
    request<{ ok: boolean; user: AuthUser }>("/api/me/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old_password, new_password }),
    }),
  users: () => request<{ users: AuthUser[] }>("/api/users"),
  createUser: (payload: {
    username: string;
    display_name: string;
    role: UserRole;
    password: string;
    email: string;
    must_change_password?: boolean;
  }) =>
    request<{ user: AuthUser }>("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  updateUser: (
    userId: number,
    payload: {
      display_name?: string;
      role?: UserRole;
      email?: string;
      is_active?: boolean;
      email_notify?: "batch" | "risk_only" | "off";
    }
  ) =>
    request<{ user: AuthUser }>(`/api/users/${userId}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  resetUserPassword: (userId: number, new_password: string, must_change_password = true) =>
    request<{ ok: boolean }>(`/api/users/${userId}/reset-password`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_password, must_change_password }),
    }),
  deleteUser: (userId: number) =>
    request<{ ok: boolean }>(`/api/users/${userId}/delete`, { method: "POST" }),
  previewUsersFromProjects: (email_domain = "shineyue.com") =>
    request<{ items: OwnerPreviewItem[]; email_domain: string }>("/api/users/preview-from-projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email_domain }),
    }),
  batchCreateUsers: (
    items: Array<{ username: string; display_name: string; email: string; role: UserRole }>,
    default_password: string
  ) =>
    request<{ created: AuthUser[]; skipped: Array<{ username?: string; display_name?: string; reason: string }> }>(
      "/api/users/batch-create",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items, default_password }),
      }
    ),
  auditLogs: (limit = 150) => request<{ logs: AuditLogEntry[] }>(`/api/audit-logs?limit=${limit}`),
  overview: () => request<OverviewResponse>("/api/overview"),
  runs: () => request<{ runs: RunSummary[] }>("/api/runs"),
  runDetail: (date: string, runId: string) =>
    request<RunDetailResponse>(`/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}`),
  markRunAborted: (date: string, runId: string) =>
    request<{ ok: boolean; status: string }>(
      `/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/mark-aborted`,
      { method: "POST" }
    ),
  deleteRun: (date: string, runId: string) =>
    request<{ ok: boolean; date: string; run_id: string; rebuilt_states: string[]; cleared_states: string[] }>(
      `/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/delete`,
      { method: "POST" }
    ),
  generateSummary: (date: string, runId: string) =>
    request<{ ok: boolean; date: string; run_id: string; ok_count: number; markdown: string }>(
      `/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/summary`,
      { method: "POST" }
    ),
  downloadReportDocx: async (date: string, runId: string, target: string, refresh = false) => {
    const qs = refresh ? "?refresh=1" : "";
    const url = `/api/reports/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/${encodeURIComponent(target)}/docx${qs}`;
    const res = await fetch(url, { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const blob = await res.blob();
    const fname =
      target === "_summary" ? `代码检查分析报告汇总_${date}_${runId}.docx` : `${date}_${target}.docx`;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  rejectedDraft: (date: string, runId: string, projectId: string) =>
    request<{ date: string; run_id: string; project_id: string; markdown: string }>(
      `/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/${encodeURIComponent(projectId)}/rejected`
    ),
  report: (date: string, runId: string, target: string) =>
    request<ReportResponse>(
      `/api/reports/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/${encodeURIComponent(target)}`
    ),
  weeklySummaryReport: (week?: string) => {
    const qs = week ? `?week=${encodeURIComponent(week)}` : "";
    return request<ReportResponse>(`/api/reports/weekly-summary${qs}`);
  },
  downloadWeeklySummaryDocx: async (week?: string, fallbackTitle?: string) => {
    const qs = week ? `?week=${encodeURIComponent(week)}` : "";
    const res = await fetch(`/api/reports/weekly-summary/docx${qs}`, { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const blob = await res.blob();
    const fname = `${fallbackTitle || `跨批次每周质量汇总报告_${week || "latest"}`}.docx`;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  filteredBatchReport: (
    date: string,
    runId: string,
    params: { level?: string; project_id?: string; q?: string }
  ) => {
    const sp = new URLSearchParams();
    if (params.level) sp.set("level", params.level);
    if (params.project_id) sp.set("project_id", params.project_id);
    if (params.q) sp.set("q", params.q);
    const qs = sp.toString();
    return request<ReportResponse>(
      `/api/reports/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/_filtered${qs ? `?${qs}` : ""}`
    );
  },
  downloadFilteredBatchReportDocx: async (
    date: string,
    runId: string,
    params: { level?: string; project_id?: string; q?: string }
  ) => {
    const sp = new URLSearchParams();
    if (params.level) sp.set("level", params.level);
    if (params.project_id) sp.set("project_id", params.project_id);
    if (params.q) sp.set("q", params.q);
    const qs = sp.toString();
    const url = `/api/reports/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/_filtered/docx${qs ? `?${qs}` : ""}`;
    const res = await fetch(url, { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const blob = await res.blob();
    const suffixParts = [date, runId];
    if (params.project_id) suffixParts.push(params.project_id);
    else if (params.q) suffixParts.push(params.q.slice(0, 20));
    if (params.level) suffixParts.push(params.level.replace("_", "-"));
    const fname = `AI代码质量审查报告_${suffixParts.join("_")}.docx`;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  batchExportReportOptions: (params: { scope: "batch" | "latest"; date?: string; run_id?: string }) => {
    const sp = new URLSearchParams();
    sp.set("scope", params.scope);
    if (params.date) sp.set("date", params.date);
    if (params.run_id) sp.set("run_id", params.run_id);
    return request<BatchExportOptionsResponse>(`/api/reports/batch-export/options?${sp.toString()}`);
  },
  downloadBatchExportZip: async (payload: {
    scope: "batch" | "latest";
    date?: string;
    run_id?: string;
    project_groups?: string[];
    project_ids?: string[];
    format: "docx" | "md";
    level?: string;
  }) => {
    const res = await fetch("/api/reports/batch-export", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(cd);
    const plainMatch = /filename="?([^";]+)"?/i.exec(cd);
    let fname = `AI代码审查报告_按项目批量导出.zip`;
    if (utf8Match?.[1]) {
      try {
        fname = decodeURIComponent(utf8Match[1]);
      } catch {
        fname = utf8Match[1];
      }
    } else if (plainMatch?.[1]) {
      fname = plainMatch[1];
    }
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  projects: () =>
    request<{ projects: CatalogProject[]; stale_thresholds?: StaleThresholds; scan_statuses?: string[] }>(
      "/api/projects"
    ),
  ownersList: () =>
    request<{ users: Array<{ id: number; username: string; display_name: string; role: UserRole; email: string }> }>(
      "/api/users?scope=owners"
    ),
  createProject: (payload: Partial<CatalogProject>) =>
    request<{ project: CatalogProject }>("/api/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  updateProject: (projectId: string, payload: Partial<CatalogProject>) =>
    request<{ project: CatalogProject }>(`/api/projects/${encodeURIComponent(projectId)}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteProject: (projectId: string) =>
    request<{ ok: boolean; project_id: string }>(`/api/projects/${encodeURIComponent(projectId)}/delete`, {
      method: "POST",
    }),
  probeGit: (git_url: string, branch = "", project_id = "", vcs_type = "") =>
    request<GitProbeResult>("/api/projects/probe-git", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        git_url,
        branch,
        ...(project_id ? { project_id } : {}),
        ...(vcs_type ? { vcs_type } : {}),
      }),
    }),
  probeAllProjectsGit: (only_active = true, project_ids?: string[]) =>
    request<{
      total: number;
      ok: number;
      failed: number;
      failed_items: Array<{ project_id: string; project_name: string; branch: string; error: string }>;
    }>("/api/projects/probe-all", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        only_active,
        ...(project_ids && project_ids.length > 0 ? { project_ids } : {}),
      }),
    }),
  batchUpdateProjectStatus: (project_ids: string[], status: string) =>
    request<{ updated: number; status: string; project_ids: string[] }>("/api/projects/batch-status", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project_ids, status }),
    }),
  batchUpdateProjectsMeta: (payload: {
    project_ids: string[];
    department?: string;
    owner?: string;
    owner_mode?: "replace" | "append" | "remove";
  }) =>
    request<{ updated: number; project_ids: string[] }>("/api/projects/batch-update", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  triageIssue: (payload: {
    project_id: string;
    fingerprint?: string;
    item_id?: string;
    level?: string;
    title?: string;
    evidence_text?: string;
    status: IssueTriageStatus;
    reason?: string;
  }) =>
    request<{
      triage: {
        project_id: string;
        fingerprint: string;
        status: IssueTriageStatus;
        reason: string;
        updated_by: string;
        updated_at: string;
      };
    }>("/api/issues/triage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  ledger: (params?: Record<string, string | number | boolean | undefined>) => {
    const sp = new URLSearchParams();
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        if (v === undefined || v === "" || v === false) continue;
        sp.set(k, v === true ? "1" : String(v));
      }
    }
    const qs = sp.toString();
    return request<LedgerResponse>(`/api/ledger${qs ? `?${qs}` : ""}`);
  },
  syncLedger: () =>
    request<{
      synced_batches: number;
      inserted: number;
      inherited: number;
      updated: number;
      skipped_cadence?: number;
      skipped_deleted?: number;
    }>("/api/ledger/sync", {
      method: "POST",
    }),
  deleteLedgerEntry: (id: number) =>
    request<{ ok: boolean; deleted: number; ids: number[] }>(`/api/ledger/${encodeURIComponent(String(id))}/delete`, {
      method: "POST",
    }),
  batchDeleteLedgerEntries: (ids: number[]) =>
    request<{ deleted: number; ids: number[] }>("/api/ledger/batch-delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    }),
  importLedgerBatch: (payload: { batch: string; filename: string; content_base64?: string; csv_text?: string }) =>
    request<{
      total_rows: number;
      updated: number;
      unchanged: number;
      skipped: number;
      errors: Array<{ row: number; reason: string }>;
    }>("/api/ledger/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  updateLedgerEntry: (
    id: number,
    payload: {
      need_fix?: string;
      planned_due_date?: string;
      is_fixed?: string;
      actual_fix_date?: string;
      remark?: string;
    }
  ) =>
    request<{ item: LedgerEntry }>(`/api/ledger/${id}/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  downloadLedgerExport: async (
    format: "xlsx" | "csv",
    params?: Record<string, string | boolean | undefined>
  ) => {
    const sp = new URLSearchParams({ format });
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        if (v === undefined || v === "" || v === false) continue;
        sp.set(k, v === true ? "1" : String(v));
      }
    }
    const url = `/api/ledger/export?${sp.toString()}`;
    const res = await fetch(url, { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `导出台账失败 (HTTP ${res.status})`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const today = new Date().toISOString().slice(0, 10);
    const fname = `代码检查记录台账_${today}.${format}`;
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  opsStorage: () => request<StorageOverview>("/api/ops/storage"),
  opsStorageCleanup: (payload: {
    action: "clean_inactive_repos" | "prune_runs" | "save_policy";
    keep_days?: number;
    keep_latest?: number;
  }) =>
    request<{ result: Record<string, unknown>; storage: StorageOverview }>("/api/ops/storage/cleanup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  downloadDbBackup: async () => {
    const res = await fetch("/api/ops/db-backup", { credentials: "same-origin" });
    if (!res.ok) {
      let msg = `备份下载失败 (HTTP ${res.status})`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const cd = res.headers.get("Content-Disposition") || "";
    const match = cd.match(/filename="?([^";]+)"?/i);
    const fname = match ? match[1] : `platform_backup_${new Date().toISOString().slice(0, 10)}.db`;
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  importProjectsCsv: (csv_text: string, mode: "upsert" | "replace" = "upsert") =>
    request<{ created: number; updated: number; errors: Array<{ line: number; project_id: string; reason: string }> }>(
      "/api/projects/import",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ csv_text, mode }),
      }
    ),
  downloadProjectsCsv: async () => {
    const res = await fetch("/api/projects/export", { credentials: "same-origin" });
    if (!res.ok) throw new Error(`导出失败 (HTTP ${res.status})`);
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = "projects.csv";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  refreshProjectMetrics: (project_ids?: string[]) =>
    request<{ scanned: number; updated: number; missing_repo: number }>("/api/projects/refresh-metrics", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project_ids }),
    }),
  codeChangeReport: (reportType: CodeChangeReportType, period?: string) => {
    const sp = new URLSearchParams({ type: reportType });
    if (period) sp.set("period", period);
    return request<CodeChangeReportResponse>(`/api/projects/code-change-report?${sp.toString()}`);
  },
  downloadCodeChangeReportDocx: async (reportType: CodeChangeReportType, period?: string, fallbackTitle?: string) => {
    const sp = new URLSearchParams({ type: reportType });
    if (period) sp.set("period", period);
    const res = await fetch(`/api/projects/code-change-report/docx?${sp.toString()}`, {
      credentials: "same-origin",
    });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const err = await res.json();
        if (err?.error) msg = err.error;
      } catch {
        // ignore
      }
      if (res.status === 401 && unauthorizedHandler) unauthorizedHandler();
      throw new Error(msg);
    }
    const blob = await res.blob();
    const fname = `${fallbackTitle || (reportType === "weekly" ? "周代码变更报告" : "月代码变更报告")}.docx`;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },
  saveStaleThresholds: (warn_days: number, critical_days: number) =>
    request<{ stale_thresholds: StaleThresholds }>("/api/projects/stale-thresholds", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ warn_days, critical_days }),
    }),
  pauseScan: (reason = "") =>
    request<PauseState>("/api/scans/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason }),
    }),
  resumeScan: () =>
    request<PauseState>("/api/scans/resume", {
      method: "POST",
    }),
  prompts: () => request<{ prompts: PromptItem[] }>("/api/prompts"),
  savePrompt: (key: string, content: string, note = "") =>
    request<{ prompts: PromptItem[] }>(`/api/prompts/${encodeURIComponent(key)}/save`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, note }),
    }),
  rollbackPrompt: (key: string, version_id: number) =>
    request<{ prompts: PromptItem[] }>(`/api/prompts/${encodeURIComponent(key)}/rollback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version_id }),
    }),
  resetPrompt: (key: string) =>
    request<{ prompts: PromptItem[] }>(`/api/prompts/${encodeURIComponent(key)}/reset`, {
      method: "POST",
    }),
  opsConfig: () => request<OpsConfigResponse>("/api/ops/config"),
  saveOpsModel: (payload: Record<string, string | boolean>) =>
    request<OpsConfigResponse>("/api/ops/model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  testOpsModel: (payload: { OPENAI_BASE_URL?: string; OPENAI_MODEL?: string; OPENAI_API_KEY?: string }) =>
    request<ModelTestResult>("/api/ops/test-model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  saveOpsRuntime: (payload: Partial<OpsRuntimeConfig>) =>
    request<OpsConfigResponse>("/api/ops/runtime", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  createGitCredential: (payload: {
    label?: string;
    protocol: "https" | "http" | "svn";
    host: string;
    path_prefix?: string;
    username: string;
    secret: string;
    is_active?: boolean;
  }) =>
    request<{ credential: GitCredentialItem; git_credentials: GitCredentialItem[] }>("/api/ops/git-credentials", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  updateGitCredential: (
    id: number,
    payload: {
      label?: string;
      protocol: "https" | "http" | "svn";
      host: string;
      path_prefix?: string;
      username: string;
      secret?: string;
      is_active?: boolean;
    }
  ) =>
    request<{ credential: GitCredentialItem; git_credentials: GitCredentialItem[] }>(
      `/api/ops/git-credentials/${id}/update`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }
    ),
  deleteGitCredential: (id: number) =>
    request<{ ok: boolean; git_credentials: GitCredentialItem[] }>(`/api/ops/git-credentials/${id}/delete`, {
      method: "POST",
    }),
  smtpConfig: () => request<{ smtp: SmtpConfig }>("/api/ops/smtp"),
  saveSmtpConfig: (payload: Partial<SmtpConfig> & { password?: string; clear_password?: boolean }) =>
    request<{ smtp: SmtpConfig }>("/api/ops/smtp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  testSmtpEmail: (payload: { to_email: string } & Partial<SmtpConfig> & { password?: string }) =>
    request<{ ok: boolean; elapsed_ms: number; error: string }>("/api/ops/smtp/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  emailLogs: (limit = 100) => request<{ logs: EmailLogEntry[] }>(`/api/email-logs?limit=${limit}`),
  retryEmailLog: (logId: number) =>
    request<EmailDispatchResult>(`/api/email-logs/${logId}/retry`, { method: "POST" }),
  sendRunEmails: (date: string, runId: string, recipient_email?: string) =>
    request<EmailDispatchResult>(
      `/api/runs/${encodeURIComponent(date)}/${encodeURIComponent(runId)}/send-emails`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(recipient_email ? { recipient_email } : {}),
      }
    ),
  doctor: () => request<DoctorReport>("/api/doctor"),
  schedule: () => request<ScheduleResponse>("/api/schedule"),
  saveSchedule: (
    payload:
      | {
        plans?: Array<{
          id?: string;
          name: string;
          enabled: boolean;
          time: string;
          weekdays: number[];
          fast: boolean;
          resume: boolean;
          force_full: boolean;
          departments: string[];
          only: string[];
        }>;
        auto_stop?: {
          enabled: boolean;
          time: string;
          weekdays: number[];
        };
      }
      | {
        enabled: boolean;
        time: string;
        weekdays: number[];
        fast: boolean;
        resume: boolean;
        force_full: boolean;
        only: string[];
      }
  ) =>
    request<ScheduleResponse>("/api/schedule", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  scanProgress: (taskId?: string | null) =>
    request<LiveProgressResponse>(
      taskId ? `/api/scans/progress?task_id=${encodeURIComponent(taskId)}` : "/api/scans/progress"
    ),
  scans: () => request<{ tasks: ScanTask[] }>("/api/scans"),
  scanDetail: (taskId: string) => request<ScanTask>(`/api/scans/${encodeURIComponent(taskId)}`),
  cancelScan: (taskId: string) =>
    request<{ task_id: string; status: string }>(`/api/scans/${encodeURIComponent(taskId)}/cancel`, {
      method: "POST",
    }),
  startScan: (payload: {
    only?: string[];
    fast?: boolean;
    force_full?: boolean;
    resume?: boolean;
    dry_run?: boolean;
    summary_only?: boolean;
    snapshot_at?: string;
    target_date?: string;
    target_run_id?: string;
  }) =>
    request<{ task_id: string; status: string; command: string }>("/api/scans", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
};
