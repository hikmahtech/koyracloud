import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { RunningDot } from "./AppsList.jsx";

describe("RunningDot (#91)", () => {
  const text = (st) => renderToStaticMarkup(<RunningDot st={st} />).replace(/<[^>]*>/g, "");
  it("does not call an unknown state offline", () => {
    expect(text(undefined)).toBe("unknown");
    expect(text({ exists: false, running: 0, desired: 0 })).toBe("offline");
    expect(text({ exists: true, running: 1, desired: 1 })).toBe("1/1");
  });
});
