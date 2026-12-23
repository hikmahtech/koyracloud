// schema.org entities shared by the prerendered and client-rendered JSON-LD.
// Each carries an absolute @id and is declared in full once per page; any other
// use on the page is a bare {"@id": ...} reference. The Person is declared in
// web/index.html (the @graph every page inherits) — keep its @id in sync with
// PERSON_ID.
export const SITE = "https://koyracloud.com";
export const PERSON_ID = `${SITE}/#arshad-ansari`;

// Hikmah Technologies is declared in full in web/index.html (id #organization,
// on every page), so the blog JSON-LD only references it — keep the id in sync.
export const HIKMAH_ORG_ID = `${SITE}/#organization`;
export const HIKMAH_ORG = { "@id": HIKMAH_ORG_ID };

export const KOYRACLOUD_ORG = {
  "@type": "Organization",
  "@id": `${SITE}/#koyracloud`,
  name: "koyracloud",
  url: SITE,
};

// The product itself. Emitted on "/" only (entry-server.jsx): it used to sit in
// the web/index.html template, which put it on every blog post and the docs too.
export const SOFTWARE_APPLICATION = {
  "@context": "https://schema.org",
  "@type": "SoftwareApplication",
  name: "koyracloud",
  applicationCategory: "DeveloperApplication",
  operatingSystem: "Linux (Docker Swarm)",
  description:
    "Open-source, self-hosted Platform-as-a-Service for Docker Swarm. Connect a git repo with a small .paas/app.yaml manifest and koyracloud builds a per-app container image, pushes it to a built-in registry, and runs it behind HTTPS — with injected secrets, persistent storage, custom domains, push-to-deploy, rollback, background workers, scheduled cron jobs and a per-app-isolated Redis bus.",
  url: `${SITE}/`,
  image: `${SITE}/og.png`,
  inLanguage: "en",
  codeRepository: "https://github.com/hikmahtech/koyracloud",
  sameAs: "https://github.com/hikmahtech/koyracloud",
  license: "https://www.gnu.org/licenses/agpl-3.0.html",
  isAccessibleForFree: true,
  offers: { "@type": "Offer", price: "0", priceCurrency: "USD" },
  author: { "@id": PERSON_ID },
  publisher: HIKMAH_ORG,
};
