// The landing page's FAQ, used twice: rendered as a visible section by
// Landing.jsx and emitted as FAQPage JSON-LD for "/" by entry-server.jsx.
// One list, so the markup never describes text the page does not show.
// Answers are plain text. Check each against README.md before changing it.
export const LANDING_FAQ = [
  {
    q: "What is koyracloud?",
    a: "koyracloud is an open-source, self-hosted Platform-as-a-Service (PaaS) for Docker Swarm. You connect a git repo with a small .paas/app.yaml manifest, or your own Dockerfile. It builds a container image and runs it behind HTTPS, with secrets, persistent storage, custom domains, push-to-deploy, rollback, background workers, cron jobs and a Redis bus.",
  },
  {
    q: "How do I self-host koyracloud?",
    a: "Clone https://github.com/hikmahtech/koyracloud, copy deploy/koyracloud.env.example to deploy/koyracloud.env and fill it in, then run ./deploy/install.sh against your swarm. You need a Docker Swarm with Traefik as the HTTPS edge. One node is enough. A swarm with more than one node also needs an NFS export the nodes can reach.",
  },
  {
    q: "Does koyracloud need Kubernetes?",
    a: "No. koyracloud runs on Docker Swarm, which is built into Docker Engine. It does not run on Kubernetes or on plain Docker without swarm mode.",
  },
  {
    q: "Is koyracloud free and open source?",
    a: "Yes. koyracloud is open source under the AGPL-3.0 license and free to self-host.",
  },
  {
    q: "Does koyracloud support background workers and cron jobs?",
    a: "Yes. In .paas/app.yaml you can declare always-on workers, scheduled cron jobs (5-field, UTC) and a shared Redis bus (redis: true) that injects a REDIS_URL scoped to the app. They all run from the same repo and image as the web app.",
  },
  {
    q: "How is koyracloud different from Vercel, Render or Heroku?",
    a: "koyracloud runs on your own Docker Swarm, so there is no cloud vendor and no per-seat or per-build price, and your code and data stay on your servers. It is built for one operator running trusted code: internal apps, client apps and side projects. It does not autoscale, has no preview environment per pull request and no managed databases.",
  },
];
