k3s answers the usual complaint about Kubernetes in a homelab. It installs with one command and brings its own ingress, load balancer and storage. So is there still a reason to pick Docker Swarm? Yes, if you want the least to learn and the least to maintain. If you want Kubernetes, k3s is the right way to run it at home.

I deployed the same small app on both to compare them: Docker Engine 29.10.2 in swarm mode and k3s v1.37.4+k3s1, each in a throwaway container, on 24 December 2026. The files below are the ones I ran. I started k3s from its `rancher/k3s` container image, not from the install script.

This post is about k3s only. For upstream Kubernetes and the general trade-off, read [Docker Swarm vs Kubernetes for a homelab](/blog/docker-swarm-vs-kubernetes-homelab).

## What k3s gives you that Swarm does not

k3s is "[a fully compliant Kubernetes distribution](https://docs.k3s.io/)" in "a binary of less than 100 MB". It packages the parts that upstream Kubernetes leaves to you: containerd, the Flannel network plugin, CoreDNS, the Traefik ingress controller, the ServiceLB load balancer, a local-path volume provisioner and a network policy controller. It also deploys [metrics-server](https://docs.k3s.io/installation/packaged-components), so autoscaling works with no extra setup.

That is a real advantage over Swarm. On Swarm you add the HTTPS router yourself, and there is no autoscaler to add.

The install is one line from the [quick start](https://docs.k3s.io/quick-start):

```bash
curl -sfL https://get.k3s.io | sh -
```

Swarm's is `docker swarm init`, on a machine that already has Docker. Neither is hard.

## The same app on both

The app is two copies of nginx with a health check, a secret mounted as a file, and a rolling update that starts the new copy before it stops the old one.

On Swarm, `stack.yaml` is 21 lines:

```yaml
services:
  web:
    image: nginx:1.29-alpine
    ports:
      - "8080:80"
    healthcheck:
      test: ["CMD", "wget", "-qO-", "http://127.0.0.1/"]
      interval: 10s
      timeout: 3s
      retries: 3
    secrets:
      - api_key
    deploy:
      replicas: 2
      update_config:
        order: start-first
        failure_action: rollback

secrets:
  api_key:
    external: true
```

```bash
printf 'not-a-real-key' | docker secret create api_key -
docker stack deploy -c stack.yaml demo
```

On k3s, `web.yaml` is 67 lines:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec:
  replicas: 2
  selector:
    matchLabels:
      app: web
  strategy:
    rollingUpdate:
      maxSurge: 1
      maxUnavailable: 0
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: web
          image: nginx:1.29-alpine
          ports:
            - containerPort: 80
          readinessProbe:
            httpGet:
              path: /
              port: 80
            periodSeconds: 10
          resources:
            requests:
              cpu: 50m
          volumeMounts:
            - name: api-key
              mountPath: /etc/secrets
              readOnly: true
      volumes:
        - name: api-key
          secret:
            secretName: api-key
---
apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  selector:
    app: web
  ports:
    - port: 80
      targetPort: 80
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: web
spec:
  rules:
    - host: web.example.com
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: web
                port:
                  number: 80
```

```bash
kubectl create secret generic api-key --from-literal=api_key=not-a-real-key
kubectl apply -f web.yaml
```

Three things stood out.

**The k3s file is three times as long, and it does more.** Its Ingress routes `web.example.com` through the bundled Traefik. The Swarm stack only publishes port 8080 on every node. To route by hostname on Swarm you deploy [Traefik as a Swarm service](https://doc.traefik.io/traefik/setup/swarm/) yourself and add labels to the stack.

**The Swarm stack ran on the first try. The k3s manifest needed one fix.** I first mounted the secret at `/run/secrets`, where Swarm puts secrets. The pods crashed, because Kubernetes mounts its service account token under `/var/run/secrets` and my read-only volume was in the way. Moving the mount to `/etc/secrets` fixed it. It is a small thing, and it is the kind of thing you learn only by hitting it.

**Autoscaling took one more command on k3s.**

```bash
kubectl autoscale deployment web --cpu=70% --min=2 --max=5
```

After a minute `kubectl get hpa` showed the CPU target and two replicas. Swarm has nothing like it. You change `replicas` yourself.

## What k3s needs

The k3s docs give [minimums](https://docs.k3s.io/installation/requirements): 2 cores and 2 GB of RAM for a server, 1 core and 512 MB for an agent. The Docker docs I checked give no separate minimum for swarm mode. The manager is the Docker daemon you already run.

In my test, an idle single-node k3s server with its default add-ons used about 800 MiB of memory. An idle single-node Swarm manager running Traefik used about 170 MiB. Both numbers are `docker stats` readings of the test container, a few minutes after start. This is one run on one machine, and the k3s number includes CoreDNS, metrics-server and a volume provisioner that the Swarm side does not have. Read it as a rough picture, not a benchmark.

For high availability, k3s with embedded etcd needs "[three or more server nodes](https://docs.k3s.io/datastore/ha-embedded)". A single server uses SQLite. Swarm also wants [three managers](https://docs.docker.com/engine/swarm/admin_guide/#maintain-the-quorum-of-managers) to survive the loss of one, so the node count is the same.

If you run Raspberry Pis, read the k3s warning first: "[etcd is write intensive; SD cards and eMMC cannot handle the IO load](https://docs.k3s.io/installation/requirements)."

## What you maintain

k3s is Kubernetes, so the Kubernetes upgrade rules apply. The [k3s upgrade guide](https://docs.k3s.io/upgrades/manual) says "the Kubernetes version skew policy applies" and tells you to plan upgrades so that they do not "skip intermediate minor versions". Kubernetes [ships about three minor releases a year](https://kubernetes.io/releases/release/) and [patches each for about a year](https://kubernetes.io/releases/). In practice you upgrade at least once a year, in order.

k3s makes each upgrade easy. You run the install script again, or let its [automated upgrades](https://docs.k3s.io/upgrades/automated) do it. The bundled parts move with it, though. The [upgrade notes](https://docs.k3s.io/upgrades) say k3s v1.32 and later install Traefik v3, where earlier versions installed Traefik v2. An upgrade can change the major version of your ingress controller.

Swarm upgrades with Docker Engine, through your package manager. There is less to read and less to break. There is also less arriving: Swarm gets fixes far more often than features. [Is Docker Swarm dead?](/blog/is-docker-swarm-dead) has the detail.

## Secrets

Swarm encrypts secrets by default: "[Secrets are encrypted during transit and at rest in a Docker swarm](https://docs.docker.com/engine/swarm/secrets/)." In Kubernetes, Secrets "[are, by default, stored unencrypted in the API server's underlying data store (etcd)](https://kubernetes.io/docs/concepts/configuration/secret/)". On k3s you turn encryption on by starting the server with [`--secrets-encryption`](https://docs.k3s.io/security/secrets-encryption). By default a Swarm manager keeps the key on its own disk, next to the data. [Autolock](https://docs.docker.com/engine/swarm/swarm_manager_locking/) changes that, but you must then unlock each manager after a restart.

## Which one to pick

Pick k3s if:

- You want Kubernetes skills, or you want `kubectl`, Helm charts and operators.
- You need autoscaling, CronJobs or network policy.
- You want ingress and storage included, not assembled.
- Each server node has 2 GB of RAM to give to k3s.

Pick Swarm if:

- You already run things with Docker Compose and want them on more than one machine.
- You want a cluster upgrade to be a Docker package upgrade.
- You are the only operator and do not need roles or policies.
- You are fine adding Traefik yourself and doing without an autoscaler.

I picked Swarm, and built the missing deploy layer on top of it. koyracloud connects a git repo, builds an image and runs it behind HTTPS on your swarm. It is open source (AGPL-3.0). [Self-hosting a PaaS on your Docker Swarm](/blog/self-hosted-paas-docker-swarm) explains what it adds, and the code is on [GitHub](https://github.com/hikmahtech/koyracloud).
