// @vitest-environment jsdom
import { describe, it, expect, vi, afterEach } from "vitest";
import { createRoot } from "react-dom/client";
import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../api", () => ({
  createApp: vi.fn(), listGithubRepos: vi.fn(() => Promise.resolve({ enabled: false })),
  listSecretKeys: vi.fn(() => Promise.resolve(["SECRET_KEY"])), deleteSecret: vi.fn(), putSecret: vi.fn(),
}));
import { createApp, deleteSecret } from "../api";
import NewApp from "./NewApp.jsx";
import { SecretsEditor } from "./AppDetail.jsx";
import { errorText } from "../components/Errors.jsx";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let root, host;
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 10)); });
async function mount(el) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  act(() => root.render(<QueryClientProvider client={client}><MemoryRouter>{el}</MemoryRouter></QueryClientProvider>));
  await tick();
}
afterEach(() => { if (root) { act(() => root.unmount()); host.remove(); root = null; } });

// What FastAPI sends for a failed field check: a list of objects, not a string.
const rejected = () => {
  const err = new Error("HTTP 422");
  err.response = { status: 422, data: { detail: [{ type: "value_error", loc: ["body", "name"], msg: "Value error, name must be lowercase", input: "My App" }] } };
  return err;
};

describe("errorText", () => {
  it("reads a string detail, a 422 list, and a response with neither", () => {
    expect(errorText({ response: { status: 409, data: { detail: "name taken" } } })).toBe("name taken");
    expect(errorText(rejected())).toBe("name must be lowercase");
    expect(errorText({ response: { status: 502, data: null } }, "Save failed")).toBe("Save failed (HTTP 502)");
    expect(errorText(new TypeError("Failed to fetch"))).toBe("Request failed: Failed to fetch");
  });
});

describe("NewApp (#171)", () => {
  it("shows a rejected field as text; it used to blank the whole page", async () => {
    createApp.mockRejectedValue(rejected());
    await mount(<NewApp />);
    await act(async () => { host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    await tick();
    expect(host.querySelector('[role="alert"]').textContent).toBe("name must be lowercase");
    expect(host.querySelector("h1").textContent).toBe("Connect a repository");
  });
});

describe("destructive actions ask first (#171)", () => {
  it("does not delete a secret when the confirm is declined", async () => {
    await mount(<SecretsEditor id="1" />);
    const del = [...host.querySelectorAll("button")].find((b) => b.textContent === "delete");
    window.confirm = vi.fn(() => false);
    act(() => del.click());
    expect(window.confirm).toHaveBeenCalled();
    expect(deleteSecret).not.toHaveBeenCalled();
    window.confirm = vi.fn(() => true);
    await act(async () => del.click());
    expect(deleteSecret).toHaveBeenCalledWith("1", "SECRET_KEY");
  });
});
