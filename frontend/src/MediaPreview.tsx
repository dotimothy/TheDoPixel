import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { googlePhotosExactSearch, pathBaseName } from "./format";
import type { PreviewItem } from "./types";

export function MediaPreview({ item, close }: { item: PreviewItem; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "unavailable">("loading");
  const [model, setModel] = useState<string | null>(null);
  const name = pathBaseName(item.path);
  const pixelName = pathBaseName(item.remote_path);
  const url = api.batchItemPreviewUrl(item.batch_id, item.id);

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
  }, []);

  useEffect(() => {
    if (item.media_kind !== "photo") return;
    const abort = new AbortController();
    void api.batchItemCamera(item.batch_id, item.id, abort.signal).then(
      ({ camera_model }) => { if (!abort.signal.aborted) setModel(camera_model); },
      () => undefined,
    );
    return () => abort.abort();
  }, [item.batch_id, item.id, item.media_kind]);

  return <dialog ref={dialog} className="home-fit-dialog media-preview" aria-labelledby="media-preview-title" onClose={close}>
    <header>
      <h2 id="media-preview-title" className="preserve-case">{name}</h2>
      <button type="button" className="secondary small" onClick={() => dialog.current?.close()}>Close</button>
    </header>
    {status === "loading" && <p role="status">Loading Preview…</p>}
    {status === "unavailable" ? (
      <p role="status">Preview Unavailable. Check that this source file is accessible and that your browser supports its format.</p>
    ) : item.media_kind === "video" ? (
      <video src={url} controls playsInline preload="metadata" aria-label={name}
        onLoadedMetadata={() => setStatus("ready")} onError={() => setStatus("unavailable")} />
    ) : (
      <img src={url} alt={name} onLoad={() => setStatus("ready")} onError={() => setStatus("unavailable")} />
    )}
    <section className="media-preview-search" aria-labelledby="media-preview-search-title">
      <h3 id="media-preview-search-title">Find in Google Photos</h3>
      <a className="secondary small" href={googlePhotosExactSearch(pixelName)} target="_blank" rel="noreferrer" title={pixelName}>Search by Filename</a>
      {model && <a className="secondary small" href={googlePhotosExactSearch(model)} target="_blank" rel="noreferrer">Search <span className="preserve-case">{model}</span></a>}
    </section>
  </dialog>;
}
