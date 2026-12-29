import { describe, it, expect } from "vitest";
import { render, getRoutes } from "./entry-server.jsx";
import { POSTS } from "./posts/index.js";
import { LANDING_FAQ } from "./landingFaq.js";

const routes = getRoutes(POSTS);
const types = (r) => [].concat(r.jsonLd || []).map((b) => b["@type"]);

describe("SEO routes", () => {
  it("gives every route its own title, description and canonical", () => {
    for (const key of ["title", "description", "canonical"]) {
      const seen = routes.map((r) => r[key]);
      expect(new Set(seen).size).toBe(seen.length);
    }
  });

  it("keeps the search titles and descriptions short enough to show whole", () => {
    const paths = [
      "/docs",
      "/blog/you-dont-need-kubernetes",
      "/blog/self-hosted-heroku-alternative",
      "/blog/open-source-vercel-alternative",
      "/blog/migrating-off-vercel",
      "/blog/self-hosted-paas-docker-swarm",
    ];
    for (const path of paths) {
      const r = routes.find((r) => r.path === path);
      expect(r.title.length, `${path} title`).toBeLessThan(60);
      expect(r.description.length, `${path} description`).toBeLessThan(160);
    }
  });

  it("marks up the landing FAQ only on /, and only questions the page shows", () => {
    const home = routes.find((r) => r.path === "/");
    expect(types(home)).toEqual(["SoftwareApplication", "FAQPage"]);
    const html = render("/", POSTS);
    for (const f of LANDING_FAQ) expect(html).toContain(f.q.replace(/'/g, "&#x27;"));
    for (const r of routes.filter((r) => r.path !== "/")) {
      expect(types(r)).not.toContain("SoftwareApplication");
    }
  });

  it("links only to posts and related slugs that exist", () => {
    const slugs = new Set(POSTS.map((p) => p.slug));
    for (const p of POSTS) {
      for (const s of p.related || []) expect(slugs.has(s), `${p.slug} related ${s}`).toBe(true);
      for (const m of p.body.matchAll(/\]\(\/blog\/([a-z0-9-]+)[)#]/g)) {
        expect(slugs.has(m[1]), `${p.slug} links /blog/${m[1]}`).toBe(true);
      }
    }
  });
});
