import { useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { api } from "./api";

export default function AdbTerminal() {
  const [status, setStatus] = useState<"idle" | "connecting" | "connected" | "closed">("idle");
  const container = useRef<HTMLDivElement>(null);
  const terminal = useRef<Terminal | null>(null);
  const socket = useRef<WebSocket | null>(null);
  const acknowledged = useRef(false);

  function send(data: Uint8Array) {
    const connection = socket.current;
    if (connection?.readyState !== WebSocket.OPEN) return;
    for (let offset = 0; offset < data.length; offset += 16 * 1024) {
      connection.send(data.slice(offset, offset + 16 * 1024));
    }
  }

  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const view = new Terminal({
      cursorBlink: true,
      fontFamily: "ui-monospace, SFMono-Regular, Consolas, monospace",
      fontSize: 13,
      scrollback: 2000,
      theme: { background: "#07110f", foreground: "#b9e7df", cursor: "#86ebd5" },
    });
    const fit = new FitAddon();
    view.loadAddon(fit);
    view.open(element);
    view.textarea?.setAttribute("aria-label", "Android Shell Input");
    terminal.current = view;
    const encoder = new TextEncoder();
    const input = view.onData((data) => send(encoder.encode(data)));
    const binary = view.onBinary((data) => send(Uint8Array.from(data, (byte) => byte.charCodeAt(0))));
    const resize = view.onResize(({ rows, cols }) => {
      if (socket.current?.readyState === WebSocket.OPEN) {
        socket.current.send(JSON.stringify({ rows, columns: cols }));
      }
    });
    const observer = new ResizeObserver(() => {
      if (element.clientWidth && element.clientHeight) fit.fit();
    });
    observer.observe(element);
    if (element.clientWidth && element.clientHeight) fit.fit();
    return () => {
      const connection = socket.current;
      socket.current = null;
      connection?.close();
      terminal.current = null;
      observer.disconnect();
      input.dispose();
      binary.dispose();
      resize.dispose();
      view.dispose();
    };
  }, []);

  function connect() {
    const view = terminal.current;
    if (!view || socket.current) return;
    if (!acknowledged.current && !window.confirm(
      "ADB shell commands can change or erase data on the Pixel, including files being transferred. Open the terminal?"
    )) return;
    acknowledged.current = true;
    const connection = api.openAdbTerminal(view.rows, view.cols);
    socket.current = connection;
    setStatus("connecting");
    view.focus();
    connection.onmessage = ({ data }) => {
      if (socket.current !== connection) return;
      if (data === "ready") {
        setStatus("connected");
        view.focus();
      } else if (data instanceof ArrayBuffer) {
        view.write(new Uint8Array(data));
      }
    };
    connection.onclose = (event) => {
      if (socket.current !== connection) return;
      socket.current = null;
      setStatus("closed");
      view.writeln(`\r\n[${event.reason || (event.wasClean ? "Terminal Closed" : "ADB Terminal Connection Lost")}]`);
    };
  }

  return <section className="panel setting-card wide-card">
    <div className="adb-terminal-bar">
      <strong role="status">{status === "connected" ? "Connected" : status === "connecting" ? "Connecting…" : "Disconnected"}</strong>
      <div className="adb-terminal-controls">
        {status === "connected" && <>
          <button type="button" className="secondary small" onClick={() => {
            terminal.current?.clear();
            terminal.current?.focus();
          }}>Clear</button>
          <button type="button" className="secondary small" onClick={() => {
            send(Uint8Array.of(3));
            terminal.current?.focus();
          }}>Ctrl+C</button>
        </>}
        {status === "connected" || status === "connecting" ? (
          <button type="button" className="secondary small" onClick={() => socket.current?.close()}>Disconnect</button>
        ) : (
          <button type="button" className="primary small" onClick={connect}>{status === "closed" ? "Reconnect" : "Connect"}</button>
        )}
      </div>
    </div>
    <div className="adb-terminal-screen" role="region" aria-label="ADB Terminal">
      <div ref={container} className="adb-terminal-emulator" />
    </div>
  </section>;
}
