# ClaimsRAG on Kubernetes

`deploy/k8s/base` is the application's Kubernetes definition. It contains only the application: Postgres with pgvector, S3, KMS, SQS, the identity provider and the model server are services you already run or buy. `deploy/k8s/overlays/kind` applies the base to a local [kind](https://kind.sigs.k8s.io/) cluster with emulators for those services; CI does this on every pull request and runs the end-to-end test against it.

Status (2026-12-04): proven on a single-node kind cluster against emulators. Not yet run on a managed cluster (EKS, GKE, AKS) or against real AWS services.

## What the base contains

| File | Object | Notes |
|---|---|---|
| `deployment.yaml` | Deployment, 2 replicas | Non-root (uid 1000), read-only root filesystem, all capabilities dropped, no service-account token, rolling update with `maxUnavailable: 0` |
| `migrate-job.yaml` | Job `claimsrag-migrate` | `alembic upgrade head` with the same configuration |
| `service.yaml` | Service, port 80 | Put your ingress or gateway in front of it; TLS terminates there |
| `pdb.yaml` | PodDisruptionBudget | A node drain takes one replica at a time |
| `hpa.yaml` | HorizontalPodAutoscaler, 2 to 6 | CPU at 70%; needs the metrics server |
| `networkpolicy.yaml` | NetworkPolicy | Only pods or namespaces labelled `claimsrag.io/client: "true"` reach port 8000 |
| `configmap.yaml` | ConfigMap `claimsrag-config` | Non-secret settings; `CHANGE-ME` marks what an overlay must set |
| `serviceaccount.yaml` | ServiceAccount | Bind it to an IAM role on EKS |

## Installing it

1. Pick the image: a published release, checked and pinned by digest as in [verify-release-image.md](verify-release-image.md), or your own build pushed to your registry (`docker build -t <registry>/claimsrag:<version> .`).
2. Create an overlay next to `overlays/kind` with:
   - `images:` naming the image and its digest (or your registry and tag);
   - a patch for `claimsrag-config` replacing every `CHANGE-ME`;
   - `CLAIMS_SOURCE: http` and `CLAIMS_API_URL` in the same patch when you have a claims-system adapter (the base ships `none`: document-only claims; see [claims-source.md](claims-source.md));
   - nothing for the emulators (`emulators.yaml`, `aws-init-job.yaml` and the two `*_ENDPOINT_URL` keys are test-only).
3. Create the Secret `claimsrag-secrets` from your secret manager (External Secrets, Sealed Secrets, CSI driver). Never commit it.

   | Key | Required | Value |
   |---|---|---|
   | `POSTGRES_DSN` | yes | `postgresql://<role>:<password>@<host>:5432/<db>`; the role must be neither superuser nor `BYPASSRLS` (see "Database role" in `local-and-production.md`) |
   | `METRICS_TOKEN` | yes | Bearer token for `/metrics`, at least 16 characters |
   | `LLM_API_KEY` | if the model endpoint needs one | |
   | `CLAIMS_API_TOKEN` | when `CLAIMS_SOURCE` is `http` | Bearer token for the claims-system adapter |
   | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | only without IRSA or Pod Identity | Prefer a role bound to the ServiceAccount |

4. Prepare what the cluster does not create: the database with `CREATE EXTENSION vector`, the bucket, the KMS key, the queue with its dead-letter queue, and the identity provider client (see "Identity provider setup" in `local-and-production.md`).
5. Apply, migrations first:

   ```bash
   kubectl delete job claimsrag-migrate --ignore-not-found   # a Job's pod template cannot be changed in place
   kubectl apply -k deploy/k8s/overlays/<yours>
   kubectl wait --for=condition=complete job/claimsrag-migrate --timeout=5m
   kubectl rollout status deployment/claimsrag --timeout=10m
   ```

6. Label the namespaces that may call the API (ingress controller, metrics scraper): `kubectl label namespace <ns> claimsrag.io/client=true`.

The application refuses to start on an incomplete production configuration, so a missed `CHANGE-ME` shows up as a pod that exits with the reason in its log, not as a pod that runs with a development default.

## Design notes

- **Probes.** Startup and liveness call `/health/live`, which depends on nothing outside the process: restarting a pod does not fix a database outage. Readiness calls `/health/ready`, which checks Postgres, so a replica that cannot reach it leaves the Service.
- **Scratch storage.** The root filesystem is read-only. `/tmp` (uploads are parsed from temporary files) and `/app/data` are `emptyDir` volumes; nothing durable is written to either in this profile.
- **The ingestion worker runs inside each replica.** More replicas drain the queue faster; there is no separate worker Deployment.
- **Memory.** The embedding model and the reranker load into each replica on first use (CPU). The request is 2 GiB and the limit 4 GiB; measure under your load before lowering them.
- **`enableServiceLinks: false`.** Kubernetes otherwise injects `<SERVICE>_PORT=tcp://...` variables for every Service in the namespace, which can collide with an application's own settings (the moto emulator reads `MOTO_PORT` as its listen port).
- **Legal holds.** Place them with `scripts/legal_holds.py`, which is in the image and needs no file; the migration Job creates its table. The base also mounts no holds file, because the file belongs to counsel or records management, not to the manifests. Mount yours from a ConfigMap or a Secret and set `LEGAL_HOLDS_FILE`; `overlays/kind/legal-holds-patch.yaml` is a working example, and the end-to-end Job checks that a held claim's documents survive a delete, a replacing upload and a purge through the Service ([retention-schedule.md](../governance/retention-schedule.md)).
- **Egress is not restricted** by the base NetworkPolicy, because the destinations differ per installation. Add an egress policy in your overlay.
- **Scaling to zero or one replica** is not supported by the HPA floor on purpose: the PodDisruptionBudget and the rolling update assume two.

## The kind overlay

```bash
kind create cluster
docker build -t claimsrag:ci .
docker save --platform linux/amd64 claimsrag:ci -o /tmp/claimsrag.tar && kind load image-archive /tmp/claimsrag.tar
kubectl apply -f deploy/k8s/overlays/kind/namespace.yaml
kubectl -n claimsrag create configmap stack-files \
  --from-file=deploy/stack/llm_stub.py --from-file=deploy/stack/claims_stub.py --from-file=deploy/stack/init_aws.py \
  --from-file=deploy/stack/e2e.py --from-file=deploy/stack/init_db.sql \
  --from-file=deploy/stack/keycloak/claimsrag-realm.json --from-file=deploy/stack/legal_holds.json
kubectl apply -k deploy/k8s/overlays/kind
kubectl -n claimsrag wait --for=condition=complete job/claimsrag-migrate job/stack-aws-init --timeout=5m
kubectl -n claimsrag rollout status deployment/claimsrag --timeout=7m
kubectl -n claimsrag apply -f deploy/k8s/overlays/kind/e2e-job.yaml
kubectl -n claimsrag logs -f job/stack-e2e
```

The `image` workflow runs exactly this, then checks that the container is uid 1000 and cannot write to its own filesystem, verifies the audit chain, and performs a rolling restart.

What it does not show: a multi-node cluster (the topology spread has one node to spread over), an enforcing network plugin on every kind version, autoscaling (no metrics server), ingress and TLS, and IAM roles for the ServiceAccount.

`tests/test_deploy_k8s.py` keeps the manifests consistent with the application without a cluster: the merged overlay configuration must pass production validation, the probes must call routes the API serves, and the security context must stay locked down.
