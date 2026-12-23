// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../api", () => ({ getEnv: vi.fn(), putEnv: vi.fn(), getCronRunLog: vi.fn() }));
import { getEnv, putEnv, getCronRunLog } from "../api";
import { EnvEditor, LiveLogs, CronRunLog } from "./AppDetail.jsx";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let root, host;
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 10)); });
async function mount(el) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  act(() => root.render(<QueryClientProvider client={client}>{el}</QueryClientProvider>));
  await tick();
}
const button = (label) => [...host.querySelectorAll("button")].find((b) => b.textContent.trim() === label);
beforeEach(() => vi.clearAllMocks());
afterEach(() => { act(() => root.unmount()); host.remove(); });

describe("EnvEditor (#92)", () => {
  it("has no editor and no Save when the read failed", async () => {
    const err = new Error("HTTP 500");
    err.response = { status: 500, data: { detail: "database is locked" } };
    getEnv.mockRejectedValue(err);
    await mount(<EnvEditor id="1" />);
    expect(host.textContent).toContain("database is locked");
    expect(host.querySelectorAll("input").length).toBe(0);
    expect(button("Save env")).toBeUndefined();
    expect(button("+ add variable")).toBeUndefined();
  });
  it("has no editor while the read is still in flight", async () => {
    getEnv.mockReturnValue(new Promise(() => {}));
    await mount(<EnvEditor id="1" />);
    expect(button("Save env")).toBeUndefined();
    expect(button("+ add variable")).toBeUndefined();
  });
  it("saves the full list after a good read, and shows a rejected save", async () => {
    getEnv.mockResolvedValue([{ key: "A", value: "1" }, { key: "B", value: "2" }]);
    const err = new Error("HTTP 500");
    err.response = { status: 500, data: { detail: "boom" } };
    putEnv.mockRejectedValue(err);
    await mount(<EnvEditor id="1" />);
    await act(async () => { button("Save env").click(); });
    await tick();
    expect(putEnv).toHaveBeenCalledWith("1", [{ key: "A", value: "1" }, { key: "B", value: "2" }]);
    expect(host.querySelector('[role="alert"]').textContent).toBe("boom");
  });
});

describe("log panes (#103)", () => {
  it("shows an empty log as no output, not as loading", async () => {
    getCronRunLog.mockResolvedValue({ status: "failed", exit_code: 1, log: "" });
    await mount(<CronRunLog id="1" jobId={2} runId={3} />);
    expect(host.textContent).toBe("(no output)");
  });

  it("keeps the live stream open on an error and replays cleanly on reconnect", async () => {
    let es;
    globalThis.EventSource = class {
      static CLOSED = 2;
      constructor() { es = this; this.readyState = 0; this.listeners = {}; this.closed = false; }
      addEventListener(name, fn) { this.listeners[name] = fn; }
      close() { this.closed = true; this.readyState = 2; }
    };
    const onDone = vi.fn();
    await mount(<LiveLogs deploy={{ id: 7 }} onDone={onDone} />);
    act(() => { es.readyState = 1; es.onopen(); es.onmessage({ data: "one" }); es.onmessage({ data: "two" }); });
    act(() => { es.readyState = 0; es.onerror(); });       // wifi blip: the browser is retrying
    expect(es.closed).toBe(false);
    expect(host.textContent).toContain("reconnecting");
    expect(host.querySelector("pre").textContent).toBe("one\ntwo");
    act(() => { es.readyState = 1; es.onopen(); ["one", "two", "three"].forEach((data) => es.onmessage({ data })); });
    expect(host.querySelector("pre").textContent).toBe("one\ntwo\nthree");
    expect(host.textContent).not.toContain("reconnecting");
    act(() => es.listeners.done({ data: "live" }));
    expect(onDone).toHaveBeenCalled();
    expect(host.textContent).toContain("live");
    delete globalThis.EventSource;
  });

  it("says so when the server refuses the stream", async () => {
    let es;
    globalThis.EventSource = class {
      static CLOSED = 2;
      constructor() { es = this; this.readyState = 0; }
      addEventListener() {}
      close() {}
    };
    await mount(<LiveLogs deploy={{ id: 7 }} />);
    act(() => { es.readyState = 2; es.onerror(); });
    expect(host.querySelector('[role="alert"]').textContent).toContain("log stream closed");
    expect(button("reconnect")).toBeDefined();
    delete globalThis.EventSource;
  });
});
