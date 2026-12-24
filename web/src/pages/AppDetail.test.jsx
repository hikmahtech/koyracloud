// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../api", () => ({ getEnv: vi.fn(), putEnv: vi.fn(), getCronRunLog: vi.fn(), getRuntimeLogs: vi.fn(), setOwner: vi.fn(), forgetLocalData: vi.fn(), listAllowedUsers: vi.fn() }));
import { getEnv, putEnv, getCronRunLog, getRuntimeLogs, setOwner, forgetLocalData, listAllowedUsers } from "../api";
import { EnvEditor, LiveLogs, CronRunLog, RuntimeLogs, OwnerForm, LocalData, pollDeploys } from "./AppDetail.jsx";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let root, host;
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 10)); });
let client;
async function mount(el) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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

describe("a failed refresh keeps what is on screen", () => {
  const fail = Object.assign(new Error("HTTP 502"), { response: { status: 502 } });
  const type = (el, value) => act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });

  it("keeps unsaved env edits, and saves them", async () => {
    getEnv.mockResolvedValueOnce([{ key: "A", value: "1" }]).mockRejectedValue(fail);
    putEnv.mockResolvedValue([]);                // the reply must not empty the editor
    await mount(<EnvEditor id="1" />);
    const value = () => host.querySelector('[aria-label="Variable value"]').value;
    type(host.querySelector('[aria-label="Variable value"]'), "new");
    await act(async () => { await client.refetchQueries(); });
    await tick();
    expect(host.textContent).toContain("Couldn’t refresh");
    expect(value()).toBe("new");
    await act(async () => { button("Save env").click(); });
    await tick();                                  // the refetch after the save fails too
    expect(putEnv).toHaveBeenCalledWith("1", [{ key: "A", value: "new" }]);
    expect(value()).toBe("new");
    expect(host.textContent).toContain("saved");
    expect(host.textContent).not.toContain("unchanged");
  });

  it("keeps the last good log and says it is old", async () => {
    getRuntimeLogs.mockResolvedValueOnce({ logs: "the crash trace" }).mockRejectedValue(fail);
    await mount(<RuntimeLogs id="1" />);
    await act(async () => { await client.refetchQueries(); });
    await tick();
    expect(host.querySelector("pre").textContent).toContain("the crash trace");
    expect(host.textContent).toContain("could not refresh");
  });
});

it("polls the deploy history while any deploy is running, whichever log is open", () => {
  const old = { id: 1, status: "live" };
  expect(pollDeploys([{ id: 2, status: "building" }, old], null)).toBe(true);   // pane closed
  expect(pollDeploys([{ id: 2, status: "building" }, old], old)).toBe(true);    // older log open
  expect(pollDeploys([old], { id: 2 })).toBe(true);                             // just started
  expect(pollDeploys([{ id: 2, status: "failed" }, old], old)).toBe(false);
  expect(pollDeploys(undefined, null)).toBe(false);
});

describe("log panes (#103)", () => {
  it("says a cron run is still running, then loads its log", async () => {
    getCronRunLog.mockResolvedValueOnce({ status: "running", log: "" }).mockResolvedValue({ status: "succeeded", log: "done" });
    await mount(<CronRunLog id="1" jobId={2} runId={3} />);
    expect(host.textContent).toContain("still running");
    await act(async () => { await client.refetchQueries(); });
    await tick();
    expect(host.textContent).toBe("done");
  });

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

  it("tries again when the server refuses the stream, then says so", async () => {
    let es, opened = 0;
    globalThis.EventSource = class {
      static CLOSED = 2;
      constructor() { es = this; this.readyState = 0; opened += 1; }
      addEventListener() {}
      close() {}
    };
    await mount(<LiveLogs deploy={{ id: 7 }} />);
    const refuse = () => act(() => { es.readyState = 2; es.onerror(); });
    vi.useFakeTimers();
    act(() => { es.onopen(); es.onmessage({ data: "one" }); });
    for (let i = 0; i < 5; i++) {                  // e.g. a 502 while the control plane restarts
      refuse();
      expect(host.textContent).toContain("reconnecting");
      expect(host.querySelector("pre").textContent).toBe("one");
      act(() => vi.advanceTimersByTime(3000));
    }
    refuse();
    vi.useRealTimers();
    expect(opened).toBe(6);
    expect(host.querySelector('[role="alert"]').textContent).toContain("log stream closed");
    expect(button("reconnect")).toBeDefined();
    delete globalThis.EventSource;
  });
});

describe("OwnerForm (#80)", () => {
  it("offers everyone who can sign in but the owner, and asks before it transfers", async () => {
    listAllowedUsers.mockResolvedValue({ admins: ["root"], members: [{ login: "bob" }, { login: "alice" }] });
    setOwner.mockResolvedValue({});
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    await mount(<OwnerForm id="1" owner="Alice" />);
    const select = host.querySelector("select");
    expect([...select.options].map((o) => o.value)).toEqual(["", "root", "bob"]);
    expect(button("Transfer").disabled).toBe(true);
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, "bob");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => { button("Transfer").click(); });
    expect(setOwner).not.toHaveBeenCalled();
    ask.mockReturnValue(true);
    await act(async () => { button("Transfer").click(); });
    await tick();
    expect(setOwner).toHaveBeenCalledWith("1", "bob");
    ask.mockRestore();
  });
});

describe("LocalData (#109)", () => {
  it("shows only when a node holds data, and asks before it forgets", async () => {
    await mount(<LocalData app={{ id: 1, local_node: null, local_dirs: [] }} />);
    expect(host.textContent).toBe("");
    act(() => root.unmount());
    host.remove();
    forgetLocalData.mockResolvedValue({});
    const ask = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    await mount(<LocalData app={{ id: 1, local_node: "node1", local_dirs: ["data"] }} />);
    expect(host.textContent).toContain("Data on node1");
    await act(async () => { button("Forget").click(); });
    expect(forgetLocalData).not.toHaveBeenCalled();
    await act(async () => { button("Forget").click(); });
    expect(forgetLocalData).toHaveBeenCalledWith(1);
    ask.mockRestore();
  });
});
