// Blog posts. Body markdown lives in sibling .md files, imported raw (Vite ?raw).
// Metadata (title/description/date/tag) is kept here so it stays consistent and
// SEO-controlled; the .md files are pure prose with no frontmatter or H1.
// Optional per post: `updated` (YYYY-MM-DD, the day the text last changed; feeds
// dateModified and the sitemap's lastmod) and `related` (slugs listed first under
// "Related posts"; the newest other posts fill up to three). `metaTitle` (under 60
// characters) and `metaDescription` (under 160) replace the <head> title and
// description that search results show; the page itself keeps title/description.
import swarmVsKubernetes from "./docker-swarm-vs-kubernetes-homelab.md?raw";
import swarmVsK3s from "./docker-swarm-vs-k3s.md?raw";
import swarmDead from "./is-docker-swarm-dead.md?raw";
import buildingInPublic from "./building-koyracloud-in-public.md?raw";
import deployFastapiReact from "./deploy-fastapi-react-homelab.md?raw";
import noKubernetes from "./you-dont-need-kubernetes.md?raw";
import migratingOffVercel from "./migrating-off-vercel.md?raw";
import selfHostedPaas from "./self-hosted-paas-docker-swarm.md?raw";
import vercelAlt from "./open-source-vercel-alternative.md?raw";
import herokuAlt from "./self-hosted-heroku-alternative.md?raw";
import pushToDeploy from "./push-to-deploy-git.md?raw";
import workersCron from "./background-workers-and-cron.md?raw";
import customDomains from "./custom-domains-automatic-https.md?raw";
import appsIntoImages from "./apps-into-images-not-nfs.md?raw";
import homelabPaas from "./homelab-paas.md?raw";

export const POSTS = [
  {
    slug: "docker-swarm-vs-kubernetes-homelab",
    title: "Docker Swarm vs Kubernetes for a homelab",
    description:
      "For a homelab that runs your own apps on a few machines, Docker Swarm is the better default. What each one makes you install and maintain, and where Kubernetes wins.",
    date: "2026-12-24",
    tag: "Comparison",
    related: ["docker-swarm-vs-k3s", "is-docker-swarm-dead", "you-dont-need-kubernetes"],
    body: swarmVsKubernetes,
  },
  {
    slug: "docker-swarm-vs-k3s",
    title: "Docker Swarm vs k3s for a homelab",
    description:
      "k3s makes Kubernetes easy to install, but it is still Kubernetes. The same app on both, tested: what k3s bundles and needs, where it wins, and when Swarm is less work.",
    date: "2026-12-24",
    tag: "Comparison",
    related: ["docker-swarm-vs-kubernetes-homelab", "is-docker-swarm-dead", "self-hosted-paas-docker-swarm"],
    body: swarmVsK3s,
  },
  {
    slug: "is-docker-swarm-dead",
    title: "Is Docker Swarm dead? No, but read this before you build on it",
    description:
      "No. Swarm mode ships in every Docker Engine and still gets fixes; Classic Swarm is what died. The evidence, what Swarm no longer gets, and the risk for a homelab.",
    date: "2026-12-24",
    tag: "Guide",
    related: ["docker-swarm-vs-kubernetes-homelab", "docker-swarm-vs-k3s", "you-dont-need-kubernetes"],
    body: swarmDead,
  },
  {
    slug: "building-koyracloud-in-public",
    title: "I built my own Vercel in a month — here's the architecture",
    description:
      "Building a self-hosted PaaS solo: the two-half control-plane/pipeline architecture, the NFS design I got wrong first, and every feature I said no to on purpose.",
    date: "2026-06-30",
    updated: "2026-12-24",
    tag: "Build log",
    body: buildingInPublic,
  },
  {
    slug: "deploy-fastapi-react-homelab",
    title: "Deploy a FastAPI + React app to your homelab",
    description:
      "A concrete walkthrough: the .paas/app.yaml manifest for a full-stack Python+Node app, build vs predeploy, build-time env traps, push-to-deploy, and adding a worker later.",
    date: "2026-06-28",
    updated: "2026-12-24",
    tag: "Tutorial",
    related: ["push-to-deploy-git", "background-workers-and-cron", "homelab-paas"],
    body: deployFastapiReact,
  },
  {
    slug: "you-dont-need-kubernetes",
    title: "You don't need Kubernetes to self-host your apps",
    metaTitle: "Self-hosting without Kubernetes: Swarm is enough",
    metaDescription:
      "You don't need Kubernetes to push a repo and get a URL. Why Docker Swarm plus a thin PaaS layer is enough machinery for a homelab.",
    description:
      "The push-a-repo-get-a-URL loop most people want doesn't require Kubernetes. Why Docker Swarm plus a thin PaaS layer is the right amount of machinery for a homelab.",
    date: "2026-06-26",
    updated: "2026-12-24",
    tag: "Opinion",
    related: ["docker-swarm-vs-kubernetes-homelab", "is-docker-swarm-dead", "self-hosted-paas-docker-swarm"],
    body: noKubernetes,
  },
  {
    slug: "migrating-off-vercel",
    title: "Self-hosting Next.js: migrating off Vercel, the honest version",
    metaTitle: "Self-host Next.js: migrating off Vercel",
    metaDescription:
      "Moving Next.js off Vercel to your own hardware: the Dockerfile, the apex domain, and the build-env, pnpm and email traps that catch people.",
    description:
      "The two genuinely fiddly parts of moving Next.js to your own hardware — the Dockerfile and the apex domain — plus the build-env, pnpm, and email traps that bite everyone.",
    date: "2026-06-25",
    updated: "2026-12-24",
    tag: "Guide",
    related: ["open-source-vercel-alternative", "custom-domains-automatic-https", "push-to-deploy-git"],
    body: migratingOffVercel,
  },
  {
    slug: "self-hosted-paas-docker-swarm",
    title: "Self-hosting a PaaS on your Docker Swarm",
    metaTitle: "Self-hosted PaaS on Docker Swarm: what you get",
    description:
      "What a self-hosted PaaS actually is, why Docker Swarm is a sane base for one, and what you get over hand-rolling compose, Traefik and a registry yourself.",
    date: "2026-06-24",
    updated: "2026-12-24",
    tag: "Guide",
    related: ["docker-swarm-vs-kubernetes-homelab", "you-dont-need-kubernetes", "push-to-deploy-git"],
    body: selfHostedPaas,
  },
  {
    slug: "open-source-vercel-alternative",
    title: "An open-source Vercel alternative for your own hardware",
    metaTitle: "Open-source, self-hosted Vercel alternative",
    description:
      "An open-source, self-hosted Vercel alternative: what you keep and what you give up when you run the git-push-to-URL loop on your own hardware.",
    date: "2026-06-20",
    updated: "2026-12-24",
    tag: "Comparison",
    related: ["migrating-off-vercel", "self-hosted-heroku-alternative", "push-to-deploy-git"],
    body: vercelAlt,
  },
  {
    slug: "self-hosted-heroku-alternative",
    title: "A self-hosted Heroku alternative: the same workflow on your own Swarm",
    metaTitle: "Self-hosted Heroku alternative on Docker Swarm",
    description:
      "Procfiles, dynos, config vars, Scheduler and the Redis add-on — mapped onto an open-source, self-hosted Heroku alternative you run on your own Docker Swarm.",
    date: "2026-06-17",
    updated: "2026-12-24",
    tag: "Comparison",
    related: ["background-workers-and-cron", "open-source-vercel-alternative", "push-to-deploy-git"],
    body: herokuAlt,
  },
  {
    slug: "push-to-deploy-git",
    title: "Push-to-deploy, without the CI yak-shave",
    description:
      "Connect a repo once, push, and it builds an image and ships it — or deploys only after your CI goes green. How the pipeline works, with live logs and rollback.",
    date: "2026-06-13",
    updated: "2026-12-24",
    tag: "Feature",
    related: ["deploy-fastapi-react-homelab", "background-workers-and-cron", "apps-into-images-not-nfs"],
    body: pushToDeploy,
  },
  {
    slug: "background-workers-and-cron",
    title: "Background workers and cron jobs on Docker Swarm, from one repo",
    description:
      "Docker Swarm has no cron scheduler. Declare always-on workers, scheduled jobs and a per-app Redis bus in one manifest, off one image — with run history and a Run-now button.",
    date: "2026-06-11",
    updated: "2026-12-24",
    tag: "Feature",
    related: ["self-hosted-heroku-alternative", "push-to-deploy-git", "deploy-fastapi-react-homelab"],
    body: workersCron,
  },
  {
    slug: "custom-domains-automatic-https",
    title: "Custom domains and automatic HTTPS, the boring way",
    description:
      "Point a record, a certificate appears, it renews itself, you forget about it. Platform subdomains via Traefik and custom domains via Cloudflare for SaaS.",
    date: "2026-06-09",
    updated: "2026-12-24",
    tag: "Feature",
    related: ["migrating-off-vercel", "push-to-deploy-git", "self-hosted-paas-docker-swarm"],
    body: customDomains,
  },
  {
    slug: "apps-into-images-not-nfs",
    title: "Why we build each app into its own image, off NFS",
    description:
      "We tried serving app code over NFS. It bit us. Here's the rewrite to per-app container images and an internal registry — and why it removed more code than it added.",
    date: "2026-06-06",
    tag: "Engineering",
    body: appsIntoImages,
  },
  {
    slug: "homelab-paas",
    title: "A homelab that pays rent",
    description:
      "Most homelab hardware sits mostly idle. Closing the gap between 'I have servers' and 'I can ship to them like a small cloud' — so a new idea costs almost no friction.",
    date: "2026-06-03",
    updated: "2026-12-24",
    tag: "Essay",
    related: ["deploy-fastapi-react-homelab", "docker-swarm-vs-kubernetes-homelab", "self-hosted-paas-docker-swarm"],
    body: homelabPaas,
  },
];

export const getPost = (slug) => POSTS.find((p) => p.slug === slug);

// ponytail: ~200 wpm word-count estimate; good enough for a "5 min read" label.
export const readingTime = (body) =>
  Math.max(1, Math.round(body.trim().split(/\s+/).length / 200));
