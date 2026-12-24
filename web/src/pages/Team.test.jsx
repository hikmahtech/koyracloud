// @vitest-environment jsdom
import { describe, it, expect, vi, afterEach } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../api", () => ({
  listApiTokens: vi.fn(() => Promise.resolve([
    { id: 1, name: "old", scope: "admin", created_by: "me", expires_at: null, app_ids: null },
    { id: 2, name: "reader", scope: "read", created_by: "me", expires_at: "2020-01-01T00:00:00Z", app_ids: [7] },
  ])),
  listApps: vi.fn(() => Promise.resolve([{ id: 7, name: "app-a" }, { id: 8, name: "app-b" }])),
  listTokenEvents: vi.fn(() => Promise.resolve({
    refused: 1, last_refused_at: "2026-01-01T00:00:00Z",
    events: [{ id: 1, at: "2026-01-01T00:00:00Z", token: "reader", method: "GET",
               route: "/api/apps/{app_id}/env", status: 403, client_ip: "192.0.2.1", reason: "not in scope" }],
  })),
  setTokenExpiry: vi.fn(() => Promise.resolve({})),
  createApiToken: vi.fn(() => Promise.resolve({ name: "bot", token: "koyra_x" })),
}));
import { createApiToken, setTokenExpiry } from "../api";
import { ApiTokens } from "./Team.jsx";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let root, host;
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 10)); });
async function mount() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  act(() => root.render(<QueryClientProvider client={client}><ApiTokens /></QueryClientProvider>));
  await tick();
}
afterEach(() => { act(() => root.unmount()); host.remove(); vi.clearAllMocks(); });

const field = (label) => host.querySelector(`[aria-label="${label}"]`);
function fill(el, value) {
  const proto = el.tagName === "SELECT" ? HTMLSelectElement : HTMLInputElement;
  Object.getOwnPropertyDescriptor(proto.prototype, "value").set.call(el, value);
  act(() => { el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input", { bubbles: true })); });
}
const check = (text) => act(() => [...host.querySelectorAll("label")].find((l) => l.textContent === text).querySelector("input").click());
const button = () => [...host.querySelectorAll("button")].find((b) => b.textContent === "Create token");
const submit = async () => { await act(async () => button().click()); await tick(); };

describe("API token form", () => {
  it("needs a scope to be chosen", async () => {
    await mount();
    fill(field("Token name"), "bot");
    expect(button().disabled).toBe(true);
    fill(field("Token scope"), "admin");
    expect(button().disabled).toBe(false);
    await submit();
    expect(createApiToken).toHaveBeenCalledWith({ name: "bot", scope: "admin", expires_in_days: null, app_ids: null });
  });

  it("makes a read token with an expiry, and does not send an empty app list as every app", async () => {
    await mount();
    fill(field("Token name"), "bot");
    fill(field("Token scope"), "read");
    expect([...field("Token expiry").options].map((o) => o.value)).toEqual(["", "7", "30", "90", "365"]);
    expect(field("Token expiry").value).toBe("");
    fill(field("Token expiry"), "30");
    check("Only some apps");
    expect(button().disabled).toBe(true);
    check("app-b");
    await submit();
    expect(createApiToken).toHaveBeenCalledWith({ name: "bot", scope: "read", expires_in_days: 30, app_ids: [8] });
  });

  it("shows each token's scope, app limit and expiry", async () => {
    await mount();
    expect(host.textContent).toContain("ADMIN");
    expect(host.textContent).toContain("1 app only");
    expect(host.textContent).toContain("expired");
  });

  it("changes the expiry of a token, after asking", async () => {
    await mount();
    expect(host.textContent).toContain("no expiry");
    const ask = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
    fill(field("Change expiry of reader"), "90");
    expect(setTokenExpiry).not.toHaveBeenCalled();
    expect(ask).toHaveBeenLastCalledWith(expect.stringContaining("makes it work again"));
    fill(field("Change expiry of reader"), "90");
    await tick();
    expect(setTokenExpiry).toHaveBeenLastCalledWith(2, 90);
    fill(field("Change expiry of reader"), "");
    await tick();
    expect(setTokenExpiry).toHaveBeenLastCalledWith(2, null);
    ask.mockRestore();
  });

  it("shows refused calls", async () => {
    await mount();
    expect(host.textContent).toContain("1 refused call, last");
    expect(host.textContent).toContain("GET /api/apps/{app_id}/env");
    expect(host.textContent).toContain("403 not in scope");
  });
});
