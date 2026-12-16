import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "./api";
import { bytes, dateTime } from "./format";
import type { GoogleStorageStatus, PhotosBackupStatus } from "./types";

const storageKey = "thedopixel.googleStorage";
const gigabytes = new Intl.NumberFormat(undefined, {
  style: "unit",
  unit: "gigabyte",
  maximumSignificantDigits: 6
});

export function usePhotosBackupStatus(serial: string | null) {
  const [status, setStatus] = useState<PhotosBackupStatus | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const refreshRequest = useRef<(() => void) | null>(null);
  useEffect(() => {
    setStatus(null);
    setRefreshing(false);
    if (!serial) return;
    const controller = new AbortController();
    let timer: number | undefined;
    let inFlight = false;

    function schedule() {
      timer = window.setTimeout(() => void poll(), 30_000);
    }

    async function poll(manual = false) {
      if (inFlight || controller.signal.aborted) return;
      window.clearTimeout(timer);
      if (!manual && document.hidden) {
        schedule();
        return;
      }
      inFlight = true;
      setRefreshing(true);
      try {
        const next = await api.devicePhotosBackup(controller.signal);
        if (!controller.signal.aborted) setStatus(next);
      } catch {
        if (!controller.signal.aborted) {
          setStatus({ state: "unavailable", label: null, items_left: null });
        }
      } finally {
        inFlight = false;
        if (!controller.signal.aborted) {
          setRefreshing(false);
          schedule();
        }
      }
    }

    refreshRequest.current = () => void poll(true);
    void poll();
    return () => {
      refreshRequest.current = null;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [serial]);
  return { status, refreshing, refresh: () => refreshRequest.current?.() };
}

interface GoogleStorageSnapshot {
  photos: number;
  used: number | null;
  limit: number | null;
  recordedAt: string;
}

function isUsage(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function readSnapshot(): GoogleStorageSnapshot | null {
  try {
    const data = JSON.parse(localStorage.getItem(storageKey) ?? "null");
    if (
      data && isUsage(data.photos)
      && (data.used === null || isUsage(data.used))
      && (data.limit === null || (isUsage(data.limit) && data.limit > 0))
      && typeof data.recordedAt === "string" && Number.isFinite(Date.parse(data.recordedAt))
    ) return data;
  } catch {
    return null;
  }
  return null;
}

export function useGoogleStorage() {
  const [snapshot, setSnapshot] = useState(readSnapshot);
  const [live, setLive] = useState<GoogleStorageStatus | null>(null);
  const [liveError, setLiveError] = useState(false);
  const [loading, setLoading] = useState(false);
  const request = useRef<AbortController | null>(null);

  const checkQuota = useCallback(async (refresh = false) => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    try {
      const read = refresh ? api.refreshGoogleStorage : api.googleStorage;
      const next = await read(controller.signal);
      if (!controller.signal.aborted) {
        setLive(next);
        setLiveError(false);
      }
    } catch {
      if (!controller.signal.aborted) setLiveError(true);
    } finally {
      if (!controller.signal.aborted) {
        request.current = null;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void checkQuota();
    const timer = window.setInterval(() => {
      if (!document.hidden && !request.current) void checkQuota();
    }, 300_000);
    return () => {
      request.current?.abort();
      window.clearInterval(timer);
    };
  }, [checkQuota]);

  function save(next: GoogleStorageSnapshot | null) {
    if (next) localStorage.setItem(storageKey, JSON.stringify(next));
    else localStorage.removeItem(storageKey);
    setSnapshot(next);
  }

  const photosUsage = snapshot ? gigabytes.format(snapshot.photos) : null;
  const quotaSummary = live?.quota && !liveError && live.state === "connected"
    ? quotaLabel(live.quota)
    : photosUsage && `${photosUsage} of Quota Used`;
  return { snapshot, save, photosUsage, quotaSummary, live, liveError, loading, checkQuota };
}

function quotaLabel(quota: NonNullable<GoogleStorageStatus["quota"]>) {
  const used = bytes(quota.used_bytes);
  return quota.limit_bytes === null ? `${used} Used` : `${used} of ${bytes(quota.limit_bytes)} Used`;
}

const connectionMessages = new Map([
  ["connected", "Google Account Connected"],
  ["cancelled", "Google Connection Canceled"],
  ["expired", "Google Sign-In Timed Out. Try Again."],
  ["failed", "Google Connection Failed. Check the OAuth Setup and Try Again."],
]);

export function PixelGoogleAccounts() {
  const [accounts, setAccounts] = useState<string[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void api.deviceGoogleAccounts(controller.signal).then(
      ({ accounts }) => {
        if (!controller.signal.aborted) setAccounts(accounts);
      },
      () => {
        if (!controller.signal.aborted) setFailed(true);
      }
    );
    return () => controller.abort();
  }, [attempt]);

  return <section className="panel google-storage pixel-google-accounts" aria-labelledby="pixel-google-accounts-title">
    <h3 id="pixel-google-accounts-title">Google Accounts on the Pixel</h3>
    {failed
      ? <div className="google-storage-content">
        <p role="status">Couldn’t read Google accounts from the Pixel.</p>
        <div className="google-storage-actions">
          <button type="button" className="secondary small" onClick={() => {
            setFailed(false);
            setAttempt((previous) => previous + 1);
          }}>Retry</button>
        </div>
      </div>
      : accounts && accounts.length
        ? <ul aria-label="Google accounts on the primary Android profile">
          {accounts.map((account) => <li key={account}>{account}</li>)}
        </ul>
        : <p role="status">{accounts ? "No Google accounts on the primary Android profile." : "Reading accounts from the Pixel…"}</p>}
  </section>;
}

export function GoogleStorage({
  snapshot, save, photosUsage, live, liveError, loading, checkQuota, connectionResult,
}: ReturnType<typeof useGoogleStorage> & { connectionResult: string | null }) {
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState("");
  const [accountAction, setAccountAction] = useState<"connect" | "disconnect" | null>(null);
  const [accountFeedback, setAccountFeedback] = useState<string | null>(null);
  const used = snapshot?.used ?? null;
  const limit = snapshot?.limit ?? null;
  const quota = live?.quota;
  const canConnect = live?.state === "disconnected" || live?.state === "reconnect";
  const canDisconnect = live?.linked;
  const connectionMessage = accountFeedback || (connectionResult && connectionMessages.get(connectionResult));

  async function changeAccount(action: "connect" | "disconnect") {
    setAccountAction(action);
    setAccountFeedback(null);
    try {
      if (action === "connect") {
        const { authorization_url } = await api.connectGoogleStorage();
        window.location.assign(authorization_url);
      } else {
        await api.disconnectGoogleStorage();
        await checkQuota();
        setAccountFeedback("Google Account Disconnected");
      }
    } catch (failure) {
      setAccountFeedback(failure instanceof Error ? failure.message : "Google account request failed.");
    } finally {
      setAccountAction(null);
    }
  }

  function update(next: GoogleStorageSnapshot | null) {
    try {
      save(next);
      setEditing(false);
      setError("");
    } catch {
      setError("Couldn’t update saved storage. Check this browser’s site storage settings.");
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const photos = Number(fields.get("photos"));
    const accountUsed = fields.get("used") === "" ? null : Number(fields.get("used"));
    const quota = fields.get("limit") === "" ? null : Number(fields.get("limit"));
    if (!isUsage(photos) || (accountUsed !== null && !isUsage(accountUsed)) || (quota !== null && (!isUsage(quota) || quota <= 0))) {
      setError("Enter nonnegative usage and a quota greater than zero.");
      return;
    }
    update({ photos, used: accountUsed, limit: quota, recordedAt: new Date().toISOString() });
  }

  return (
    <section className="panel google-storage" aria-labelledby="google-storage-title">
      <h3 id="google-storage-title">Google Storage Quota</h3>
      <div className="google-storage-content">
        {quota && <div className="google-storage-usage">
          <strong>{quotaLabel(quota)}</strong>
          {quota.email && <span className="preserve-case">{quota.email}</span>}
          {quota.limit_bytes !== null && quota.limit_bytes > 0 && (
            <progress aria-label="Google Account Storage Used" value={Math.min(quota.used_bytes, quota.limit_bytes)} max={quota.limit_bytes} />
          )}
          <small>Last Checked <time dateTime={quota.checked_at}>{dateTime(quota.checked_at)}</time></small>
        </div>}
        {(liveError || live?.state === "unavailable") && <p role="status">Google Storage Quota Unavailable</p>}
        {live?.state === "not_configured" && <p>Configure Google OAuth to fetch your account quota automatically.</p>}
        {canConnect && <p>{live.can_connect
          ? "Connect the same Google account the Pixel uses for backup."
          : <>Open the dashboard at <a href={live.origin}>{live.origin}</a> to connect Google.</>}
        </p>}
        {(canConnect || canDisconnect || live?.state === "unavailable" || liveError) && <div className="google-storage-actions">
          {canConnect && live.can_connect && <button type="button" className="secondary small" disabled={accountAction !== null} onClick={() => void changeAccount("connect")}>
            {accountAction === "connect" ? "Connecting…" : live.state === "reconnect" ? "Reconnect Google Account" : "Connect Google Account"}
          </button>}
          {!canConnect && <button type="button" className="secondary small" disabled={loading || accountAction !== null} onClick={() => void checkQuota(true)}>
            {loading ? "Refreshing…" : "Refresh Quota"}
          </button>}
          {canDisconnect && <button type="button" className="secondary small" disabled={accountAction !== null} onClick={() => void changeAccount("disconnect")}>
            {accountAction === "disconnect" ? "Disconnecting…" : "Disconnect Google Account"}
          </button>}
        </div>}
        {connectionMessage && <p role="status">{connectionMessage}</p>}
        {snapshot && (
          <div className="google-storage-usage">
            <strong>Recorded Google Photos Usage · {photosUsage}</strong>
            {!quota && (used !== null || limit !== null) && (
              <span>Google Account · {used !== null ? `${gigabytes.format(used)} Used` : ""}
                {limit !== null && (used !== null ? ` of ${gigabytes.format(limit)}` : `${gigabytes.format(limit)} Quota`)}
              </span>
            )}
            {!quota && used !== null && limit !== null && (
              <progress aria-label="Google Account Storage Used" value={Math.min(used, limit)} max={limit} />
            )}
            <small>Last Recorded <time dateTime={snapshot.recordedAt}>{dateTime(snapshot.recordedAt)}</time></small>
          </div>
        )}
        {editing && <p>Enter the usage from Google One to keep a record in this browser.</p>}
        {!editing && <div className="google-storage-actions">
          <button className="secondary small" type="button" onClick={() => setEditing(true)}>{snapshot ? "Update Usage" : "Record Usage"}</button>
        </div>}
        {editing && (
          <form className="google-storage-form" onSubmit={submit}>
            <label>Google Photos Used (GB)<input name="photos" type="number" min="0" step="any" inputMode="decimal" required defaultValue={snapshot?.photos} /></label>
            <label>Google Account Used (GB)<input name="used" type="number" min="0" step="any" inputMode="decimal" placeholder="Optional" defaultValue={used ?? undefined} /></label>
            <label>Google Account Quota (GB)<input name="limit" type="number" min="0" step="any" inputMode="decimal" placeholder="Optional" defaultValue={limit ?? undefined} /></label>
            <div className="google-storage-actions">
              <button className="primary small" type="submit">Save Usage</button>
              <button className="secondary small" type="button" onClick={() => { setEditing(false); setError(""); }}>Cancel</button>
              {snapshot && <button className="secondary small" type="button" onClick={() => update(null)}>Clear Recorded Usage</button>}
            </div>
            {error && <p role="alert">{error}</p>}
          </form>
        )}
      </div>
    </section>
  );
}
