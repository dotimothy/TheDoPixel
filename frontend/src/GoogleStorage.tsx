import { useState, type FormEvent } from "react";
import { dateTime } from "./format";

const storageKey = "thedopixel.googleStorage";
const gigabytes = new Intl.NumberFormat(undefined, {
  style: "unit",
  unit: "gigabyte",
  maximumSignificantDigits: 6
});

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

  function save(next: GoogleStorageSnapshot | null) {
    if (next) localStorage.setItem(storageKey, JSON.stringify(next));
    else localStorage.removeItem(storageKey);
    setSnapshot(next);
  }

  return { snapshot, save, photosUsage: snapshot ? gigabytes.format(snapshot.photos) : null };
}

export function GoogleStorage({ snapshot, save, photosUsage }: ReturnType<typeof useGoogleStorage>) {
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState("");
  const used = snapshot?.used ?? null;
  const limit = snapshot?.limit ?? null;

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
    <details className="home-fold google-storage">
      <summary>{photosUsage ? `Google Storage · ${photosUsage} Used by Photos` : "Google Storage Quota"}</summary>
      <div className="google-storage-content">
        {snapshot && (
          <div className="google-storage-usage">
            <strong>Google Photos Uses {photosUsage}</strong>
            {(used !== null || limit !== null) && (
              <span>Google Account · {used !== null ? `${gigabytes.format(used)} Used` : ""}
                {limit !== null && (used !== null ? ` of ${gigabytes.format(limit)}` : `${gigabytes.format(limit)} Quota`)}
              </span>
            )}
            {used !== null && limit !== null && (
              <progress aria-label="Google Account Storage Used" value={Math.min(used, limit)} max={limit} />
            )}
            <small>Last Recorded <time dateTime={snapshot.recordedAt}>{dateTime(snapshot.recordedAt)}</time></small>
          </div>
        )}
        <p>Use the same Google account as the Pixel. Enter the usage from Google One to keep a record in this browser.</p>
        <div className="google-storage-actions">
          <a className="secondary small" href="https://one.google.com/storage" target="_blank" rel="noreferrer">Open Google One</a>
          {!editing && <button className="secondary small" type="button" onClick={() => setEditing(true)}>{snapshot ? "Update Usage" : "Record Usage"}</button>}
        </div>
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
    </details>
  );
}
