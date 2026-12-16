// @vitest-environment jsdom
import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { api } from "./api";
import { usePhotosBackupStatus } from "./GoogleStorage";
import type { PhotosBackupStatus } from "./types";

it("refreshes Photos backup status immediately without overlapping checks", async () => {
  const initial: PhotosBackupStatus = { state: "not_open", label: null, items_left: null };
  const updated: PhotosBackupStatus = { state: "visible", label: "Backing up", items_left: 2 };
  let complete!: (status: PhotosBackupStatus) => void;
  const read = vi.spyOn(api, "devicePhotosBackup").mockResolvedValueOnce(initial).mockImplementationOnce(
    () => new Promise((resolve) => { complete = resolve; })
  );
  const { result, unmount } = renderHook(() => usePhotosBackupStatus("pixel"));

  try {
    await act(async () => {});
    expect(result.current.status).toEqual(initial);
    expect(read).toHaveBeenCalledTimes(1);

    act(() => {
      result.current.refresh();
      result.current.refresh();
    });
    expect(read).toHaveBeenCalledTimes(2);
    expect(result.current.refreshing).toBe(true);

    await act(async () => { complete(updated); });
    expect(result.current.status).toEqual(updated);
    expect(result.current.refreshing).toBe(false);
  } finally {
    unmount();
    read.mockRestore();
  }
});
