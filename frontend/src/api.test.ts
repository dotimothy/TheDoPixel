import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";

describe("storage adoption API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("supplies the legacy adoption acknowledgement automatically", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      disk_id: "disk:8,96",
      adopted_uuid: "adopted-uuid",
      migrated_primary: false,
      force_adoptable_enabled: false,
      storage: {},
      device: {}
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    }));
    vi.stubGlobal("fetch", fetchMock);

    await api.adoptStorage("disk:8,96", false, false);

    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(String(request.body))).toMatchObject({
      disk_id: "disk:8,96",
      acknowledgement: "ERASE disk:8,96",
      force_adoptable: false,
      migrate_primary: false
    });
  });

  it("renders FastAPI validation details as readable text", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      detail: [{
        type: "missing",
        loc: ["body", "acknowledgement"],
        msg: "Field required"
      }]
    }), {
      status: 422,
      headers: { "Content-Type": "application/json" }
    })));

    await expect(api.adoptStorage("disk:8,96", false, false))
      .rejects.toThrow("acknowledgement: Field required");
  });

  it("unmounts by exact Android disk ID", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      disk_id: "disk:8,96",
      unmounted_volume_ids: ["public:8,97"],
      storage: {},
      device: {}
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    }));
    vi.stubGlobal("fetch", fetchMock);

    await api.unmountStorage("disk:8,96");

    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/device/storage/unmount");
    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(String(request.body))).toEqual({ disk_id: "disk:8,96" });
  });

  it("runs the ADB speed test on the active connection", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      connection_mode: "network",
      serial: "192.168.1.35:5555",
      size_bytes: 33554432,
      duration_seconds: 2,
      bytes_per_second: 16777216,
      megabytes_per_second: 16,
      megabits_per_second: 134.217728,
      checksum_verified: true,
      temporary_files_removed: true
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await api.adbSpeedTest();

    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/device/adb-speed-test");
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "POST" });
    expect(result.megabytes_per_second).toBe(16);
  });

  it("runs an advanced Android shell command with a bounded timeout", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      command: "getprop ro.product.model",
      return_code: 0,
      stdout: "Pixel",
      stderr: "",
      output_truncated: false
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    }));
    vi.stubGlobal("fetch", fetchMock);

    await api.runAdbShell("getprop ro.product.model", 12);

    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/device/adb-shell");
    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect(request.method).toBe("POST");
    expect(JSON.parse(String(request.body))).toEqual({
      command: "getprop ro.product.model",
      timeout_seconds: 12
    });
  });

  it("requires the fixed acknowledgement for a Pixel Relay tree reset", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      destination_root: "/sdcard/DCIM/Camera/PixelRelay",
      batch_count: 0,
      item_count: 0,
      confirmed_batches_purged: 0,
      unconfirmed_batches_cancelled: 0,
      items_purged: 0,
      items_cancelled: 0,
      known_files_deleted: 0,
      known_bytes_deleted: 0
    }), {
      status: 200,
      headers: { "Content-Type": "application/json" }
    }));
    vi.stubGlobal("fetch", fetchMock);

    await api.cleanSlateStorage();

    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/device/storage/clean-slate");
    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect(request.method).toBe("POST");
    expect(JSON.parse(String(request.body))).toEqual({
      acknowledgement: "DELETE PIXEL RELAY TREE"
    });
  });

  it("lets the server choose the initial source folder for its host OS", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      path: "C:\\Users\\pixel",
      parent: "C:\\Users",
      entries: [],
      shortcuts: []
    }), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetchMock);

    await api.serverDirectories();

    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/system/directories");
  });

  it("preserves a Windows drive path when browsing sources", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      path: "E:\\Camera Roll",
      parent: "E:\\",
      entries: [],
      shortcuts: []
    }), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetchMock);

    await api.serverDirectories("E:\\Camera Roll");

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/v1/system/directories?path=E%3A%5CCamera%20Roll"
    );
  });
});

describe("ADB terminal stream", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("displays split output frames before the command exits", async () => {
    const encoder = new TextEncoder();
    const onOutput = vi.fn();
    const { readable, writable } = new TransformStream<Uint8Array>();
    const writer = writable.getWriter();
    const fetchMock = vi.fn().mockResolvedValue(new Response(readable));
    vi.stubGlobal("fetch", fetchMock);
    const signal = new AbortController().signal;

    const exit = api.streamAdbShell("printf relay", onOutput, signal);
    await writer.write(encoder.encode('{"type":"output","text":"re'));
    await writer.write(encoder.encode('lay"}\n'));
    await vi.waitFor(() => expect(onOutput).toHaveBeenCalledWith("relay"));

    await writer.write(encoder.encode('{"type":"exit","return_code":0,"output_truncated":false}\n'));
    await writer.close();
    await expect(exit).resolves.toMatchObject({ return_code: 0, output_truncated: false });
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/device/adb-shell/stream", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ command: "printf relay" }),
      signal,
    }));
  });
});
