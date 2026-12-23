// Post-build prerenderer. Takes the SPA shell Vite produced (dist/index.html)
// and the SSR bundle (dist-server/entry-server.js), and writes a fully-rendered
// static HTML file per public route — real content + correct <head> — so crawlers
// and AI agents get server-side HTML with no JavaScript required.
//
// Run by `npm run build` after `vite build` and `vite build --ssr`.
import { readFileSync, writeFileSync, mkdirSync, rmSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const dist = join(__dirname, "dist");

const { render, getRoutes, loadPosts } = await import("./dist-server/entry-server.js");
// Payload first (when PAYLOAD_URL is set), local files fill in / serve alone.
const { posts: POSTS, fromPayload } = await loadPosts();

const SITE = "https://koyracloud.com";
const escXml = (s) =>
  String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

// The pristine SPA shell, read once and used as the template for every route.
const template = readFileSync(join(dist, "index.html"), "utf-8");

// The control plane serves this copy for every non-prerendered path (/apps/*,
// /team, ...), i.e. the dashboard. It must carry no analytics tag: our own
// dashboard use was most of koyracloud.com's GA traffic (#132).
writeFileSync(join(dist, "app.html"), template);

// GA4 gtag, baked in at build time and only into the prerendered marketing pages
// below, when KOYRA_GA_MEASUREMENT_ID is set (unset => no tag, the self-host
// default). The loader stays static so Search Console's "Google Analytics"
// verification can read it from the served HTML. `config` (what sends hits) is
// skipped for a signed-in browser: "/" is also the dashboard's home, and the
// dashboard sets the flag and ga-disable (see App.jsx).
const GA_ID = process.env.KOYRA_GA_MEASUREMENT_ID || "";
function injectGA(html) {
  if (!GA_ID) return html;
  const tag =
    `    <script async src="https://www.googletagmanager.com/gtag/js?id=${GA_ID}"></script>\n` +
    `    <script>window.koyraGA='${GA_ID}';window.dataLayer=window.dataLayer||[];function gtag(){dataLayer.push(arguments);}` +
    `gtag('js',new Date());(function(){var s;try{s=localStorage.getItem('koyra_signed_in')}catch(e){}` +
    `if(s==='1'){window['ga-disable-${GA_ID}']=true}else{gtag('config','${GA_ID}')}})();</script>\n  `;
  return html.replace("</head>", tag + "</head>");
}

const escAttr = (s) =>
  String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
// Escape `<` in JSON-LD so a literal "</script>" in data can't break out of the tag.
const escJson = (obj) => JSON.stringify(obj).replace(/</g, "\\u003c");

function setTitle(html, v) {
  return html.replace(/<title>[\s\S]*?<\/title>/, () => `<title>${escAttr(v)}</title>`);
}
function setAttrContent(html, sel, value) {
  // sel like 'name="description"' or 'property="og:title"'. Replaces the content="" of the matching meta.
  const re = new RegExp(`(<meta\\s+${sel}\\s+content=")[^"]*(")`, "i");
  return html.replace(re, (_, a, b) => a + escAttr(value) + b);
}
function setCanonical(html, href) {
  return html.replace(/(<link\s+rel="canonical"\s+href=")[^"]*(")/i, (_, a, b) => a + escAttr(href) + b);
}
function injectJsonLd(html, blocks) {
  const tags = (Array.isArray(blocks) ? blocks : [blocks])
    .map((b) => `    <script type="application/ld+json">${escJson(b)}</script>\n  `)
    .join("");
  return html.replace("</head>", tags + "</head>");
}

function buildHtml(route, appHtml) {
  let html = template;
  html = setTitle(html, route.title);
  html = setAttrContent(html, 'name="description"', route.description);
  html = setAttrContent(html, 'property="og:title"', route.title);
  html = setAttrContent(html, 'property="og:description"', route.description);
  html = setAttrContent(html, 'property="og:url"', route.canonical);
  html = setAttrContent(html, 'name="twitter:title"', route.title);
  html = setAttrContent(html, 'name="twitter:description"', route.description);
  html = setCanonical(html, route.canonical);
  if (route.ogType) html = setAttrContent(html, 'property="og:type"', route.ogType);
  if (route.jsonLd) html = injectJsonLd(html, route.jsonLd);
  html = html.replace('<div id="root"></div>', () => `<div id="root">${appHtml}</div>`);
  // Hydration must see the same list SSR used; only needed when Payload contributed.
  if (fromPayload && route.path.startsWith("/blog")) {
    const json = JSON.stringify(POSTS).replace(/</g, "\\u003c").replace(/\u2028|\u2029/g, " ");
    html = html.replace("</body>", () => `<script id="__POSTS__" type="application/json">${json}</script>\n  </body>`);
  }
  return injectGA(html);
}

function outPath(routePath) {
  if (routePath === "/") return join(dist, "index.html");
  return join(dist, routePath, "index.html");
}

const routes = getRoutes(POSTS);
for (const route of routes) {
  const appHtml = render(route.path, POSTS);
  const html = buildHtml(route, appHtml);
  const out = outPath(route.path);
  mkdirSync(dirname(out), { recursive: true });
  writeFileSync(out, html);
  console.log(`prerendered ${route.path} -> ${out.replace(dist, "dist")}`);
}

// sitemap.xml — generated from the same routes the prerenderer just wrote, so a
// new post is in the sitemap automatically (no hand-maintained list to drift).
// lastmod is the day the post last changed: `updated` when set, else its date.
const dateBySlug = Object.fromEntries(POSTS.map((p) => [p.slug, p.updated || p.date]));
const sitemap =
  `<?xml version="1.0" encoding="UTF-8"?>\n` +
  `<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n` +
  routes
    .map((r) => {
      const slug = r.path.startsWith("/blog/") ? r.path.slice(6) : null;
      const lastmod = slug && dateBySlug[slug] ? `\n    <lastmod>${String(dateBySlug[slug]).slice(0, 10)}</lastmod>` : "";
      const priority = r.path === "/" ? "1.0" : r.path === "/docs" ? "0.9" : slug ? "0.8" : "0.7";
      return `  <url>\n    <loc>${r.canonical}</loc>${lastmod}\n    <changefreq>${slug ? "monthly" : "weekly"}</changefreq>\n    <priority>${priority}</priority>\n  </url>`;
    })
    .join("\n") +
  `\n</urlset>\n`;
writeFileSync(join(dist, "sitemap.xml"), sitemap);
console.log(`wrote sitemap.xml (${routes.length} urls)`);

// blog/rss.xml — POSTS is already newest-first.
const rss =
  `<?xml version="1.0" encoding="UTF-8"?>\n` +
  `<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n  <channel>\n` +
  `    <title>koyracloud blog</title>\n` +
  `    <link>${SITE}/blog</link>\n` +
  `    <atom:link href="${SITE}/blog/rss.xml" rel="self" type="application/rss+xml" />\n` +
  `    <description>Self-hosting a PaaS on Docker Swarm — push-to-deploy, custom domains, workers, and moving off Vercel and Heroku onto your own hardware.</description>\n` +
  `    <language>en</language>\n` +
  POSTS.map((p) =>
    `    <item>\n` +
    `      <title>${escXml(p.title)}</title>\n` +
    `      <link>${SITE}/blog/${p.slug}</link>\n` +
    `      <guid>${SITE}/blog/${p.slug}</guid>\n` +
    `      <pubDate>${new Date(p.date).toUTCString()}</pubDate>\n` +
    `      <description>${escXml(p.description)}</description>\n` +
    `    </item>`,
  ).join("\n") +
  `\n  </channel>\n</rss>\n`;
mkdirSync(join(dist, "blog"), { recursive: true });
writeFileSync(join(dist, "blog", "rss.xml"), rss);
console.log(`wrote blog/rss.xml (${POSTS.length} items)`);

// The SSR bundle is a build artifact, not something to ship in the image.
rmSync(join(__dirname, "dist-server"), { recursive: true, force: true });
console.log(`prerendered ${routes.length} routes`);
