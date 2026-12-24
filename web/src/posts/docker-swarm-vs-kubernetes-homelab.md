For a homelab that runs your own apps on one to five machines, pick Docker Swarm. It is already inside Docker, it reads Compose files, and it needs very little upkeep. Pick Kubernetes if you want to learn Kubernetes, if you need autoscaling, or if the software you want to run only ships as a Helm chart or an operator.

That is the short answer. The rest of this post shows what each choice costs you, with links to the Docker and Kubernetes docs so you can check each claim. I ran the Swarm commands on Docker Engine 29.10.2, on two throwaway nodes, on 24 December 2026.

If your real question is whether you need an orchestrator like Kubernetes at all to get a push-and-deploy workflow, read [You don't need Kubernetes to self-host your apps](/blog/you-dont-need-kubernetes) first.

## What you install

**Swarm:** nothing. The Docker docs say "[Docker Swarm mode is built into the Docker Engine](https://docs.docker.com/engine/swarm/)". If Docker runs on your machines, you have Swarm.

**Kubernetes:** a control plane, plus add-ons. The [control plane](https://kubernetes.io/docs/concepts/overview/components/) is kube-apiserver, etcd, kube-scheduler and kube-controller-manager. Each node also runs a kubelet and a container runtime. Then you add the parts that are not included:

- **A network plugin.** The kubeadm guide says: "[You must deploy a Container Network Interface (CNI) based Pod network add-on so that your Pods can communicate with each other](https://kubernetes.io/docs/setup/production-environment/tools/kubeadm/create-cluster-kubeadm/#pod-network)."
- **An ingress controller.** The Ingress docs say: "[You must have an Ingress controller to satisfy an Ingress. Only creating an Ingress resource has no effect](https://kubernetes.io/docs/concepts/services-networking/ingress/#prerequisites)."
- **A storage provisioner**, if any app keeps data.

A distribution such as k3s bundles those add-ons, which removes most of the install work. It does not remove the rest of this post. I compare it on its own in [Docker Swarm vs k3s for a homelab](/blog/docker-swarm-vs-k3s).

## A Swarm cluster in three commands

On the first machine:

```bash
docker swarm init
```

If the machine has more than one IP address, add `--advertise-addr <ip>`. The command prints a `docker swarm join` line with a token. Run that line on each other machine. Then start a service:

```bash
docker service create --name web --replicas 2 --publish 8080:80 nginx:alpine
```

Two copies of nginx now run somewhere in the cluster, and port 8080 answers on every node. That is the [routing mesh](https://docs.docker.com/engine/swarm/ingress/): "All nodes participate in an ingress routing mesh."

The day-two commands are just as short:

```bash
docker service scale web=4
docker service update --image nginx:1.29-alpine --update-order start-first --update-failure-action rollback web
docker service rollback web
docker node update --availability drain <node-name>
```

In order: run four copies, roll out a new image one task at a time, go back to the previous version, and empty a node before you reboot it. In my test, draining one node moved its two tasks to the other node in under ten seconds.

To reach the same point with kubeadm you need machines with "[2 GB or more of RAM](https://kubernetes.io/docs/setup/production-environment/tools/kubeadm/install-kubeadm/)" and 2 CPUs for the control plane, a container runtime, the kubeadm packages, a pod network, and then your Deployment and Service manifests. None of that is hard. It is more parts, and each part has its own version and its own docs.

## What you maintain

This is where the two differ most at home, because nobody pays you to do upgrades there.

Kubernetes moves fast. "[Kubernetes releases currently happen approximately three times per year](https://kubernetes.io/releases/release/)." The project [maintains the three most recent minor releases](https://kubernetes.io/releases/), and each one gets about a year of patches. You cannot jump ahead either: the [version skew policy](https://kubernetes.io/releases/version-skew-policy/) requires the API server "to not skip minor versions when upgrading". So a cluster you leave alone for 18 months is out of support, and catching up means several upgrades in a row. Your add-ons have their own release notes to read each time.

Swarm moves slowly. You upgrade Docker Engine with your package manager, one node at a time, after you [drain the node](https://docs.docker.com/engine/swarm/swarm-tutorial/drain-node/). There are no cluster add-ons to keep in step: the scheduler, the overlay network, service discovery, the routing mesh and secrets are all part of the engine.

The slow pace has a cost. Swarm gets fixes far more often than features. I go through the evidence in [Is Docker Swarm dead?](/blog/is-docker-swarm-dead)

## High availability works the same way

Both keep cluster state in a quorum of control nodes. For Swarm, the [admin guide](https://docs.docker.com/engine/swarm/admin_guide/#maintain-the-quorum-of-managers) has the table: three managers survive the loss of one, five survive the loss of two. A highly available Kubernetes control plane needs the same odd numbers: the docs say "[you should run etcd as a cluster with an odd number of members](https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/)".

If a Swarm loses quorum, the same guide says, "swarm tasks on existing worker nodes continue to run", but you cannot change anything until quorum is back. With a single manager there is no fault tolerance. That is fine for a one-box homelab if you [back up `/var/lib/docker/swarm`](https://docs.docker.com/engine/swarm/admin_guide/#back-up-the-swarm).

## Where Kubernetes wins

Swarm is smaller because it does less. These gaps are real.

- **Autoscaling.** Kubernetes has the [HorizontalPodAutoscaler](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/), which adds and removes copies to match CPU, memory or custom metrics. Swarm has no autoscaler. You run [`docker service scale`](https://docs.docker.com/reference/cli/docker/service/scale/) yourself.
- **Ecosystem.** A lot of software ships a [Helm](https://helm.sh/docs/) chart or an [operator](https://kubernetes.io/docs/concepts/extend-kubernetes/operator/). On Swarm you write the stack file yourself, and there is nothing like an operator that runs a database for you.
- **Storage.** Kubernetes has [persistent volumes and storage classes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/). A Swarm volume uses the `local` driver by default, so the data stays on one node unless you point the volume at shared storage such as NFS. Swarm can use CSI plugins through [cluster volumes](https://github.com/moby/moby/blob/master/docs/cluster_volumes.md), but you install each plugin on the nodes yourself.
- **Scheduled jobs.** Kubernetes has [CronJob](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/). Swarm can [run a job to completion](https://docs.docker.com/reference/cli/docker/service/create/#running-as-a-job), but nothing starts one on a schedule.
- **Network policy and access control.** Kubernetes has [NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/) and [RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/). Swarm has neither. Anyone who can use the Docker API on a manager controls the whole cluster, and the Docker docs warn that "[only trusted users should be allowed to control your Docker daemon](https://docs.docker.com/engine/security/)".
- **File format.** `docker stack deploy` "[uses the legacy Compose file version 3 format](https://docs.docker.com/engine/swarm/stack-deploy/)", so not every current Compose feature works in a stack.
- **Skills.** If you want Kubernetes on your CV, a homelab cluster is a good way to learn it. Swarm will not teach you Kubernetes.

## Where Swarm wins

- **One format.** A stack file is a Compose file with a `deploy:` section. You probably have Compose files already.
- **Secrets are encrypted from the start.** "[Secrets are encrypted during transit and at rest in a Docker swarm](https://docs.docker.com/engine/swarm/secrets/)." Kubernetes Secrets "[are, by default, stored unencrypted in the API server's underlying data store (etcd)](https://kubernetes.io/docs/concepts/configuration/secret/)" until you turn on encryption at rest. One limit: by default the Swarm manager keeps the key on the same disk. To protect against a stolen disk or backup, turn on [autolock](https://docs.docker.com/engine/swarm/swarm_manager_locking/). You then unlock each manager by hand after a restart.
- **Fewer parts to break.** There is no separate network plugin, DNS add-on or ingress controller to version and debug.
- **No extra daemons.** A Swarm manager is the Docker daemon you already run. It works on a single node too.

## What I had to add on Swarm

koyracloud and the apps behind it run on a multi-node Swarm. Three of the gaps above needed work.

- **HTTPS routing.** The routing mesh forwards ports. It does not route by hostname or issue certificates. [Traefik runs as a Swarm service](https://doc.traefik.io/traefik/setup/swarm/) for that.
- **Data.** Folders that must survive a redeploy sit on NFS-backed volumes, so an app can start on any node. An app that keeps data on one node's local disk has to be pinned to that node. My first design put too much on NFS, and [I rewrote it](/blog/apps-into-images-not-nfs).
- **Cron.** koyracloud has its own scheduler that starts Swarm jobs, because Swarm will not. [Background workers and cron](/blog/background-workers-and-cron) describes it.

On Kubernetes, each of those is built in or a well-known add-on. On Swarm they were mine to wire up.

## How to decide

Choose Kubernetes if any of these is true:

- You want to learn Kubernetes.
- You need autoscaling.
- The software you want only ships as a Helm chart or an operator.
- Several people deploy to the cluster and they should not all be admins.

Otherwise choose Swarm. You can still move later. Your images stay the same, and [Kompose](https://kompose.io/) converts Compose files into Kubernetes manifests.

koyracloud is the deploy layer I built on top of Swarm: connect a git repo and it builds an image and runs it behind HTTPS. It is open source (AGPL-3.0). [Self-hosting a PaaS on your Docker Swarm](/blog/self-hosted-paas-docker-swarm) explains what it adds, and the code is on [GitHub](https://github.com/hikmahtech/koyracloud).
