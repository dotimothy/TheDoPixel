import type {
  AuditEntry,
  AdbSpeedTestResult,
  FtpSpeedTestResult,
  InternetSpeedTestResult,
  Batch,
  BatchPlan,
  FailedItemInventory,
  BackedUpInventory,
  Dashboard,
  DeviceTelemetry,
  Device,
  GoogleStorageStatus,
  PhotosBackupStatus,
  PixelStorage,
  QueueSummary,
  RelaySettings,
  ServerDirectoryListing,
  StorageOptions,
  SourceFile,
  SourceRoot,
  StorageAdoptionOperation,
  StoragePrimarySwitchOperation,
  SystemLog,
  User
} from "./types";

let csrfToken = "";

export class ApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function apiErrorDetails(payload: unknown, status: number): { message: string; code?: string } {
  if (!payload || typeof payload !== "object") {
    return { message: `Request failed (${status})` };
  }
  const record = payload as Record<string, unknown>;
  const code = typeof record.code === "string" ? record.code : undefined;
  if (typeof record.message === "string") return { message: record.message, code };
  if (typeof record.detail === "string") return { message: record.detail, code };
  if (Array.isArray(record.detail)) {
    const validationMessages = record.detail.flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const issue = item as Record<string, unknown>;
      const location = Array.isArray(issue.loc)
        ? issue.loc.filter((part) => part !== "body").map(String).join(".")
        : "";
      const message = typeof issue.msg === "string" ? issue.msg : "Invalid value";
      return [`${location ? `${location}: ` : ""}${message}`];
    });
    if (validationMessages.length) return { message: validationMessages.join("; "), code };
  }
  return { message: `Request failed (${status})`, code };
}

async function fetchResponse(path: string, init: RequestInit): Promise<Response> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData)) headers.set("Content-Type", "application/json");
  if (init.method && !["GET", "HEAD"].includes(init.method)) headers.set("X-CSRF-Token", csrfToken);
  const response = await fetch(`/api/v1${path}`, { ...init, headers, credentials: "same-origin" });
  if (!response.ok) {
    let payload: unknown = {};
    try {
      payload = await response.json();
    } catch {
      // Preserve the HTTP fallback.
    }
    const error = apiErrorDetails(payload, response.status);
    throw new ApiError(error.message, response.status, error.code);
  }
  return response;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  return (await fetchResponse(path, init)).json() as Promise<T>;
}

function speedTestPath(path: string, testId?: string): string {
  return testId ? `${path}?${new URLSearchParams({ test_id: testId })}` : path;
}

export const api = {
  health: () => request<{ status: string; configured: boolean; version: string; revision?: string | null }>("/health"),
  async me(): Promise<User> {
    const user = await request<User>("/auth/me");
    csrfToken = user.csrf_token;
    return user;
  },
  async login(username: string, password: string): Promise<User> {
    const user = await request<User>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password })
    });
    csrfToken = user.csrf_token;
    return user;
  },
  logout: () => request<{ ok: true }>("/auth/logout", { method: "POST" }),
  shutdownServer: () =>
    request<{ shutdown_requested: true }>("/server/shutdown", { method: "POST" }),
  restartServer: () =>
    request<{ restarting: true }>("/server/restart", { method: "POST" }),
  dashboard: () => request<Dashboard>("/dashboard"),
  stopQueue: () => request<QueueSummary>("/queue/stop", { method: "POST" }),
  startQueue: () => request<QueueSummary>("/queue/start", { method: "POST" }),
  device: () => request<Device>("/device"),
  deviceGoogleAccounts: (signal: AbortSignal) =>
    request<{ accounts: string[] }>("/device/google-accounts", { signal }),
  devicePhotosBackup: (signal: AbortSignal) =>
    request<PhotosBackupStatus>("/device/photos-backup", { signal }),
  googleStorage: (signal: AbortSignal) => request<GoogleStorageStatus>("/google-storage", { signal }),
  refreshGoogleStorage: (signal: AbortSignal) =>
    request<GoogleStorageStatus>("/google-storage/refresh", { method: "POST", signal }),
  connectGoogleStorage: () =>
    request<{ authorization_url: string }>("/google-storage/connect", { method: "POST" }),
  disconnectGoogleStorage: async () => { await fetchResponse("/google-storage", { method: "DELETE" }); },
  refreshDevice: () => request<Device>("/device/refresh", { method: "POST" }),
  restartAdbServer: () =>
    request<{
      restarted: boolean;
      stop_returncode: number;
      stop_output?: string | null;
      start_output?: string | null;
      device: Device;
    }>("/device/adb-server/restart", { method: "POST" }),
  runAdbShell: (command: string, timeoutSeconds = 30) =>
    request<{
      command: string;
      return_code: number;
      stdout: string;
      stderr: string;
      output_truncated: boolean;
    }>("/device/adb-shell", {
      method: "POST",
      body: JSON.stringify({ command, timeout_seconds: timeoutSeconds })
    }),
  openAdbTerminal: (rows: number, columns: number) => {
    const url = new URL("/api/v1/device/adb-terminal", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    socket.addEventListener("open", () => socket.send(JSON.stringify({
      csrf_token: csrfToken, rows, columns,
    })), { once: true });
    return socket;
  },
  streamAdbShell: async (command: string, onOutput: (text: string) => void, signal: AbortSignal) => {
    const response = await fetchResponse("/device/adb-shell/stream", {
      method: "POST",
      body: JSON.stringify({ command }),
      signal,
    });
    const reader = response.body?.getReader();
    if (!reader) throw new Error("ADB shell did not return an output stream");
    const decoder = new TextDecoder();
    let pending = "";
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        pending += decoder.decode(value, { stream: true });
        const lines = pending.split("\n");
        pending = lines.pop() ?? "";
        for (const line of lines) {
          const event = JSON.parse(line) as
            | { type: "output"; text: string }
            | { type: "exit"; return_code: number; output_truncated: boolean }
            | { type: "error"; message: string };
          if (event.type === "output") onOutput(event.text);
          else if (event.type === "exit") return event;
          else throw new Error(event.message);
        }
      }
      throw new Error("ADB shell disconnected before reporting an exit code");
    } finally {
      reader.releaseLock();
    }
  },
  adbSpeedTest: (testId?: string) =>
    request<AdbSpeedTestResult>(speedTestPath("/device/adb-speed-test", testId), { method: "POST" }),
  internetSpeedTest: (testId?: string, signal?: AbortSignal) =>
    request<InternetSpeedTestResult>(
      `/device/internet-speed-test?${new URLSearchParams({
        wait_for_idle: "true",
        ...(testId ? { test_id: testId } : {}),
      })}`,
      { method: "POST", signal },
    ),
  ftpConnectionTest: (settings: {
    ftp_host: string;
    ftp_port: number;
    ftp_username: string;
    ftp_password?: string;
    ftp_destination_root: string;
  }) =>
    request<{ connected: true; server: string; destination_root: string }>(
      "/device/ftp-connection-test",
      { method: "POST", body: JSON.stringify(settings) }
    ),
  ftpSpeedTest: (settings?: {
    ftp_host: string;
    ftp_port: number;
    ftp_username: string;
    ftp_password?: string;
    ftp_destination_root: string;
  }, testId?: string) =>
    request<FtpSpeedTestResult>(speedTestPath("/device/ftp-speed-test", testId), {
      method: "POST",
      body: settings ? JSON.stringify(settings) : undefined
    }),
  enableAdbOverIp: (port = 5555) =>
    request<{
      enabled: boolean;
      connected: boolean;
      port: number;
      address?: string | null;
      serial?: string | null;
      addresses: string[];
      connection_attempts: {
        serial: string;
        returncode: number;
        output: string;
      }[];
      port_diagnostics: {
        inspection_supported: boolean;
        adb_tcp_port_before_restart?: number | null;
        listeners: {
          name?: string | null;
          pid?: number | null;
          fd?: number | null;
          local_address: string;
          identity_inferred?: boolean;
        }[];
        inspection_error?: string | null;
      };
      device?: Device;
    }>("/device/adb-over-ip", {
      method: "POST",
      body: JSON.stringify({ port })
    }),
  pixelStorage: () => request<PixelStorage>("/device/storage"),
  storageOptions: (refresh = false) =>
    request<StorageOptions>(`/device/storage-options${refresh ? "?refresh=true" : ""}`),
  adoptStorage: (
    diskId: string,
    forceAdoptable: boolean,
    migratePrimary: boolean
  ) =>
    request<StorageAdoptionOperation>("/device/storage/adopt", {
      method: "POST",
      body: JSON.stringify({
        disk_id: diskId,
        // Older running backends still validate this field. Supplying it here
        // preserves compatibility without requiring the operator to type it.
        acknowledgement: `ERASE ${diskId}`,
        force_adoptable: forceAdoptable,
        migrate_primary: migratePrimary
      })
    }),
  storageAdoption: () =>
    request<{ operation: StorageAdoptionOperation | null }>("/device/storage/adoption"),
  dismissStorageAdoption: () =>
    request<{ dismissed: true }>("/device/storage/adoption/dismiss", { method: "POST" }),
  switchPrimaryStorage: (targetUuid: string) =>
    request<StoragePrimarySwitchOperation>("/device/storage/primary-switch", {
      method: "POST",
      body: JSON.stringify({ target_uuid: targetUuid })
    }),
  storagePrimarySwitch: () =>
    request<{ operation: StoragePrimarySwitchOperation | null }>(
      "/device/storage/primary-switch"
    ),
  dismissStoragePrimarySwitch: () =>
    request<{ dismissed: true }>("/device/storage/primary-switch/dismiss", {
      method: "POST"
    }),
  unmountStorage: (diskId: string) =>
    request<{
      disk_id: string;
      unmounted_volume_ids: string[];
      storage: unknown;
      device: Device;
    }>("/device/storage/unmount", {
      method: "POST",
      body: JSON.stringify({ disk_id: diskId })
    }),
  purgeStorageOrphans: (paths: string[]) =>
    request<{ deleted: string[]; deleted_count: number }>("/device/storage/orphans/purge", {
      method: "POST",
      body: JSON.stringify({ paths })
    }),
  freePixelSpace: () =>
    request<{ deleted: string[]; deleted_count: number; directories_checked: number; cache_trim_supported: boolean; cache_trimmed: boolean; free_before_bytes?: number | null; free_after_bytes?: number | null; reclaimed_bytes?: number | null; tracked_files_deleted: number }>("/device/storage/free-space", {
      method: "POST"
    }),
  cleanSlateStorage: () =>
    request<{
      destination_root: string;
      batch_count: number;
      item_count: number;
      confirmed_batches_purged: number;
      unconfirmed_batches_cancelled: number;
      items_purged: number;
      items_cancelled: number;
      known_files_deleted: number;
      known_bytes_deleted: number;
    }>("/device/storage/clean-slate", {
      method: "POST",
      body: JSON.stringify({ acknowledgement: "DELETE PIXEL RELAY TREE" })
    }),
  serverDirectories: (path?: string) =>
    request<ServerDirectoryListing>(
      `/system/directories${path ? `?path=${encodeURIComponent(path)}` : ""}`
    ),
  sources: () => request<SourceRoot[]>("/sources"),
  createSource: (name: string, path: string) =>
    request<SourceRoot>("/sources", { method: "POST", body: JSON.stringify({ name, path }) }),
  removeSource: (id: number) =>
    request<{
      id: number;
      name: string;
      path: string;
      discovered_records_retained: number;
      originals_deleted: false;
    }>(`/sources/${id}`, { method: "DELETE" }),
  scanSource: (id: number, fullVerify = false) =>
    request<{
      files: SourceFile[];
      skipped: { path: string; reason: string }[];
      stats: {
        examined: number;
        candidates: number;
        cached: number;
        hashed: number;
        hash_workers: number;
        full_verify: boolean;
      };
    }>(`/sources/${id}/scan`, {
      method: "POST",
      body: JSON.stringify({ paths: null, full_verify: fullVerify })
    }),
  // Sources & Imports needs both ready and active files so its totals can
  // explain the difference between scan discoveries and batchable media.
  files: () => request<SourceFile[]>("/files?unbatched_only=false"),
  upload: (file: File) => {
    const form = new FormData();
    form.append("media", file);
    return request<SourceFile>("/uploads", { method: "POST", body: form });
  },
  batches: () => request<Batch[]>("/batches"),
  failedItems: () => request<FailedItemInventory>("/batches/failed-items"),
  retryAllFailedItems: () =>
    request<{ retried: number; batch_count: number }>("/batches/failed-items/retry", {
      method: "POST"
    }),
  backedUpItems: (limit = 250, offset = 0) =>
    request<BackedUpInventory>(`/backups/items?limit=${limit}&offset=${offset}`),
  batch: (id: string) => request<Batch>(`/batches/${id}`),
  batchItemPreviewUrl: (batchId: string, itemId: string) =>
    `/api/v1/batches/${encodeURIComponent(batchId)}/items/${encodeURIComponent(itemId)}/preview`,
  batchItemCamera: (batchId: string, itemId: string, signal: AbortSignal) =>
    request<{ camera_model: string | null }>(
      `/batches/${encodeURIComponent(batchId)}/items/${encodeURIComponent(itemId)}/camera`, { signal }
    ),
  deleteBatch: (id: string) =>
    request<{ id: string; name: string; file_count: number }>(`/batches/${id}`, {
      method: "DELETE"
    }),
  createBatch: (name: string | undefined, fileIds: number[]) =>
    request<Batch[]>("/batches", {
      method: "POST",
      body: JSON.stringify({
        ...(name ? { name } : {}),
        file_ids: fileIds
      })
    }),
  planBatch: (name: string | undefined, fileIds: number[]) =>
    request<BatchPlan>("/batches/plan", {
      method: "POST",
      body: JSON.stringify({
        ...(name ? { name } : {}),
        file_ids: fileIds
      })
    }),
  telemetry: (hours = 24, maxPoints = 240) =>
    request<DeviceTelemetry>(`/device/telemetry?hours=${hours}&max_points=${maxPoints}`),
  retryBatch: (id: string, includePurgeFailures = true) =>
    request<{ retried: number }>(`/batches/${id}/retry`, {
      method: "POST",
      body: JSON.stringify({ include_purge_failures: includePurgeFailures })
    }),
  retriggerBatch: (id: string) =>
    request<Batch>(`/batches/${id}/retrigger`, { method: "POST" }),
  pauseBatch: (id: string) =>
    request<Batch>(`/batches/${id}/pause`, { method: "POST" }),
  resumeBatch: (id: string) =>
    request<Batch>(`/batches/${id}/resume`, { method: "POST" }),
  restoreCompletedBatch: (id: string) =>
    request<Batch>(`/batches/${id}/restore-completed`, { method: "POST" }),
  cancelBatch: (id: string) =>
    request<Batch>(`/batches/${id}/cancel`, {
      method: "POST",
      body: JSON.stringify({ acknowledgement: "CANCEL BATCH" })
    }),
  skipStalledBatch: (id: string) =>
    request<Batch>(`/batches/${id}/skip`, { method: "POST" }),
  confirmBatch: (id: string) =>
    request<Batch>(`/batches/${id}/confirm`, {
      method: "POST",
      body: JSON.stringify({ acknowledgement: "I verified this batch in Google Photos" })
    }),
  confirmReadyBatches: () =>
    request<{ verified: number; batch_ids: string[] }>("/batches/confirm-ready", {
      method: "POST",
      body: JSON.stringify({ acknowledgement: "I verified this batch in Google Photos" })
    }),
  purgeBatch: (id: string) =>
    request<Batch & { purged_bytes?: number; purged_file_count?: number }>(`/batches/${id}/purge`, {
      method: "POST"
    }),
  audit: () => request<AuditEntry[]>("/audit"),
  logs: (limit = 500) => request<SystemLog[]>(`/logs?limit=${limit}`),
  settings: () => request<RelaySettings>("/settings"),
  updateApp: () => request<{ updated: boolean; restarting: boolean; message: string }>("/app/update", { method: "POST" }),
  updateSettings: (payload: {
    device_serial?: string;
    expected_primary_uuid?: string;
    connection_mode?: "network" | "usb" | "ftp";
    ftp_host?: string;
    ftp_port?: number;
    ftp_username?: string;
    ftp_password?: string;
    ftp_destination_root?: string;
    destination_root?: string;
    import_root?: string;
    max_batch_files?: number;
    max_batch_bytes?: number;
    reserve_bytes?: number;
    pause_temperature_c?: number;
    resume_temperature_c?: number;
  }) => request<Partial<RelaySettings>>("/settings", {
      method: "PATCH",
      body: JSON.stringify(payload)
    })
};
