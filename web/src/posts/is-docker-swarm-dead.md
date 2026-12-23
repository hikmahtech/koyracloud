No. Docker Swarm mode is part of every current Docker Engine, and it still gets bug fixes and security fixes. What died is an older product with almost the same name. Swarm is not growing much either, though, and you should know what that means before you build a homelab on it.

I checked everything below on 24 December 2026.

## Two things are called Docker Swarm

- **Classic Swarm** was a separate tool that clustered Docker hosts from the outside. Its repository is [archived](https://github.com/docker-archive/classicswarm), and its last change was in June 2020. The Docker docs call it "[no longer actively developed](https://docs.docker.com/engine/swarm/)".
- **Swarm mode** is what `docker swarm init` starts. The same page says "Docker Swarm mode is built into the Docker Engine". Its core is [SwarmKit](https://github.com/moby/swarmkit), a part of the Moby project.

Many "Swarm is dead" posts mix the two up. Others date from the time Docker sold its Enterprise business to Mirantis. Mirantis wrote then that "[the primary orchestrator going forward is Kubernetes](https://www.mirantis.com/blog/mirantis-acquires-docker-enterprise-platform-business/)" and that it expected to support Swarm "for at least two years". That read like a countdown. It did not turn out to be one.

## The evidence that Swarm is maintained

- **It ships.** Docker Engine 29.10.2 came out on 10 December 2026 ([release notes](https://docs.docker.com/engine/release-notes/29/)). I ran `docker swarm init` on it, joined a second node, and deployed services, a stack, a secret and a job. All of it worked.
- **It gets fixes.** The [29.10.0 notes](https://docs.docker.com/engine/release-notes/29/#29100) from 16 November 2026 list several Swarm fixes. Two examples: overlay networking that did not recover after a network partition, and services that leaked a virtual IP address. The same release lets engines that use the nftables firewall backend join a swarm, marked experimental.
- **It gets security fixes.** [29.9.3](https://docs.docker.com/engine/release-notes/29/#2993), from 3 November 2026, fixed two Swarm vulnerabilities. One left overlay networks without their encryption and spoofing protection after a firewalld flush. The other was in how SwarmKit hands out manager certificates.
- **The code moves.** The SwarmKit repository had 132 commits on its main branch in the twelve months to 24 December 2026. The latest was on 17 December ([commit history](https://github.com/moby/swarmkit/commits/master/)). I counted with the GitHub API, and the number includes merge commits.
- **A company sells support for it.** In July 2025 Mirantis wrote: "[Swarm will be fully supported through at least 2030 as part of Mirantis Kubernetes Engine 3](https://www.mirantis.com/blog/mirantis-guarantees-long-term-support-for-swarm/)." That is a promise to paying customers about a commercial product. It is not a promise about the free engine. It does show that a company has a business reason to keep SwarmKit working.

## What Swarm does not get

Maintained is not the same as developed. Here is what has slowed or stopped.

- **Few new features.** The Docker Engine 29 release notes cover 10 November 2025 to 10 December 2026. They mention Swarm on 47 lines, and 26 of those lines start with "Fix". The additions are small, such as a memory swappiness option for services in 29.0.0.
- **An old file format.** `docker stack deploy` "[uses the legacy Compose file version 3 format](https://docs.docker.com/engine/swarm/stack-deploy/)". The same note says the current Compose specification "isn't compatible with the `docker stack deploy` command".
- **No autoscaler, no scheduled jobs, no network policy.** Kubernetes has all three. [Docker Swarm vs Kubernetes for a homelab](/blog/docker-swarm-vs-kubernetes-homelab) lists the gaps with sources.
- **A thin ecosystem.** New self-hosted software often documents Docker Compose and Kubernetes, and not Swarm. You adapt the Compose file yourself.
- **A much slower pace than Kubernetes.** "[Kubernetes releases currently happen approximately three times per year](https://kubernetes.io/releases/release/)", each with new features. Nobody is closing that gap for Swarm.

## Is that a problem for a homelab?

Less than it sounds, for three reasons.

**The job is small and fixed.** A homelab orchestrator has to run containers on a few machines, restart them, move them when a node goes down, roll out updates and hold secrets. Swarm has done all of that for years. A slow pace also means there is little to relearn after an upgrade.

**The way out is cheap.** Your images do not change. Your stack files are Compose files, and [Kompose](https://kompose.io/) converts Compose files into Kubernetes manifests. You would have to redo ingress and storage.

**The alternative has upkeep too.** Kubernetes [patches each minor release for about a year](https://kubernetes.io/releases/) and does not let you skip one when you upgrade. That holds for k3s as well. [Docker Swarm vs k3s for a homelab](/blog/docker-swarm-vs-k3s) compares the two on the same app.

The risks that remain:

- Docker could remove swarm mode from the engine one day. Nothing in the docs or the release notes says so today. Nobody has promised that it will stay either.
- When you hit a rare bug, fewer people have hit it before you, so answers are harder to find.
- Swarm skills are worth less on the job market than Kubernetes skills.

If one of those is a deal-breaker for you, use k3s.

## Check it yourself

```bash
docker version --format '{{.Server.Version}}'
docker info --format '{{.Swarm.LocalNodeState}}'
```

The first line prints your engine version. The second prints `inactive` on a machine that is not in a swarm and `active` on one that is.

Then open the newest [Docker Engine release notes](https://docs.docker.com/engine/release-notes/) and search the page for "Swarm". If a year of releases goes by with no Swarm lines, change your mind.

I build on Swarm. koyracloud is an open-source (AGPL-3.0) deploy layer for it: connect a git repo and it builds an image and runs it behind HTTPS. If you are still deciding whether you need an orchestrator like Kubernetes at all, read [You don't need Kubernetes to self-host your apps](/blog/you-dont-need-kubernetes). The code is on [GitHub](https://github.com/hikmahtech/koyracloud).
