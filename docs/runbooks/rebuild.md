# Runbook: rebuild the environment from scratch

From an empty Google Cloud project to Sentinel running on GKE (backend, console behind IAP, the OpenTelemetry
Demo as target system, Chaos Mesh, telemetry and SLOs) and back to the free always-on resources. Every step is
a script or a Terraform apply; the only hand-made pieces are the project, its billing link and the console's
OAuth client, because Google allows no tool to make them.

Spend: the always-on layer is ~$0/month. A work window costs ~$0.15/hour for the cluster plus ~$0.03/hour for
the console's load balancer. The whole budget is one $50 credit with a billing cut-off at $45 (ADR-0003).

Values used below: project `sentinel-ai-v2`, region `us-central1`, zone `us-central1-a`, owner `<owner>` (the
personal Google login that owns the project), billing admin `<billing admin>` (the university login that owns
the billing account). Kube context of the GKE cluster: `gke_sentinel-ai-v2_us-central1-a_sentinel`.

## 0. Tools

`gcloud` (with `gke-gcloud-auth-plugin`), `terraform` ≥ 1.6, `kubectl`, `helm` 3, `uv`, `docker`, `gh`, `git`,
`curl`, `openssl`. Sign in once per laptop:

```bash
gcloud auth login <owner>
gcloud auth login <billing admin>
gcloud components install gke-gcloud-auth-plugin
```

Scripts take the owner from `GCP_OWNER` and never use the gcloud default account. No application-default
credentials and no service account keys are needed anywhere.

## 1. Project, billing, state bucket (once per project)

Follow `infra/README.md` → *First run*: create the project as the owner, give the billing admin
`roles/billing.projectManager`, link the education billing account, create the Terraform state bucket, then

```bash
cd infra/bootstrap
cp terraform.tfvars.example terraform.tfvars   # project_id, billing_account, billing_admin: never committed
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<owner>)
export TF_VAR_billing_access_token=$(gcloud auth print-access-token --account=<billing admin>)
terraform init -backend-config=bucket=sentinel-ai-v2-tfstate
terraform apply
```

This creates the $50 budget and its alert emails, the `budget-guard` function (cuts billing at $45) and the
`window-reaper` function (closes a window left up 10 hours and removes what it leaves: disks, alert policies,
the console's load balancer and address). Test the cut-off as `infra/README.md` describes.

Check: `gcloud billing projects describe sentinel-ai-v2 --format='value(billingEnabled)'` prints `True`.

## 2. Always-on environment layer (once per project)

```bash
cd infra/env
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<owner>)
terraform init -backend-config=bucket=sentinel-ai-v2-tfstate
terraform apply -var project_id=sentinel-ai-v2 -var cluster=false
```

This makes the VPC, Artifact Registry (`sentinel`), Secret Manager (`db-password` with a generated value, and
empty `iap-client-id` / `iap-client-secret`), the node, agents and CI service accounts, the TLS policy and
the GitHub Workload Identity Federation pool. CI can now push images with no key: on every push to `main` it
tests, builds `backend:<sha>` and `console:<sha>`, pushes them and then moves branch `deploy` to that commit.
Argo CD deploys `deploy`, never a commit without images.

Check: push any commit to `main`, then `gh run watch` ends green and
`git ls-remote origin deploy` shows that commit.

## 3. The console's OAuth client (once per project, by hand)

IAP needs an OAuth client, and since 2025 only the Cloud Console can create one. In the Cloud Console of the
project, signed in as the owner:

1. Google Auth Platform → *Get started*: app name `Sentinel console`, support email `<owner>`, audience
   **External**, contact `<owner>`, accept the policy, *Create*.
2. *Audience*: leave it in **Testing**; *Test users* → add `<owner>`. Nobody else can sign in.
3. *Clients* → *Create client* → **Web application**, name `sentinel-iap`. Copy the client ID and secret.
4. Open the client, add the authorized redirect URI
   `https://iap.googleapis.com/v1/oauth/clientIds/<CLIENT_ID>:handleRedirect`, *Save*.
5. Store both values; the prompt keeps them out of shell history:

   ```bash
   read -r "v?Client ID: " && printf %s "$v" | gcloud secrets versions add iap-client-id --data-file=- --project sentinel-ai-v2 --account <owner>; unset v
   read -r "v?Client secret: " && printf %s "$v" | gcloud secrets versions add iap-client-secret --data-file=- --project sentinel-ai-v2 --account <owner>; unset v
   ```

   (Those are zsh; in bash use `read -rp "Client ID: " v`.) Without this step a window still works, but the
   console has no address: `up.sh` creates no Ingress without the IAP client (fail closed).

## 4. Open a work window

```bash
GCP_OWNER=<owner> infra/env/up.sh
```

About 25 minutes. In order: the cluster (one Spot `e2-standard-4`), a global address for the console, IAP
access for `GCP_OWNER` only, the `postgres` and `iap-oauth` Secrets from Secret Manager, Postgres, the
OpenTelemetry Demo, Chaos Mesh, Argo Rollouts, Argo CD with AppProject `sentinel` and the Application (with the console's
host), then the SLOs and burn-rate alerts once span metrics exist. It prints the console's address,
`https://<address with dashes>.nip.io`. The certificate is issued 15–60 minutes after the Ingress appears.

Checks:

```bash
CTX=gke_sentinel-ai-v2_us-central1-a_sentinel
scripts/k8s_smoke.sh $CTX                     # migrations and pgvector
scripts/otel_demo_smoke.sh $CTX               # the shop answers, checkouts succeed
kubectl --context $CTX -n argocd get application sentinel   # Synced, Healthy
kubectl --context $CTX -n sentinel get managedcertificate   # Active
curl -sI https://<host>/ | head -3            # 302 to accounts.google.com: IAP
```

Then open `https://<host>` signed in as the owner: the console loads incidents and services. Another Google
account is refused.

### A release of Sentinel

A push to `main` is a release: once CI has the images, Argo CD applies the commit and Argo Rollouts puts the new backend
beside the old one ([ADR-0012](../adr/0012-one-acts-two-may-run.md)). It takes over after about three minutes, or is taken
away.

```bash
kubectl --context $CTX -n sentinel get rollout sentinel-backend         # Healthy, Paused (on trial), Degraded (turned down)
kubectl --context $CTX -n sentinel describe rollout sentinel-backend | tail -20
kubectl --context $CTX -n sentinel logs -l app.kubernetes.io/component=release-check   # what spoke against it
```

After a release was turned down the old one keeps working and Argo CD shows the application as degraded. Revert the
commit on `main`; nothing has to be done in the cluster.

## 5. Run the scenarios

For the evaluation, in a target-only window (step 2 with `TARGET_ONLY=1`): this puts the working tree's Sentinel there and
runs all six scenarios three times as a Job, about 4.5 hours. The laptop may sleep; after a lost node the Job goes on with what is
missing. Its identity (`deploy/eval/identity.yaml`) injects the faults, never Sentinel's.

```bash
GCP_OWNER=<owner> RUNS=3 infra/env/live_subset.sh
kubectl --context $CTX -n sentinel-eval logs -f job/live-subset
```

One scenario by hand, with your own kube context, through a port-forward:

```bash
( while true; do kubectl --context $CTX -n sentinel port-forward svc/sentinel-backend 8000:8000; sleep 1; done ) &
uv run --group eval python -m evaluation.live_eval --context $CTX --scenario memory_leak
kill %1
uv run python -m faults recover-all --context $CTX    # if a run was interrupted
```

The five v1 scenarios (memory leak, CPU spike, killed service, network latency, cache failure) and a bad deploy
are detected, diagnosed and remediated in 1–6 minutes each. If the API is unreachable the eval refuses to inject
("Cannot read existing incidents"); rerun the missing ones with `--scenario a,b`.

## 6. Close the window

```bash
GCP_OWNER=<owner> infra/env/down.sh
```

It deletes the Argo CD Application (no cascade) and the Ingress first, so GKE removes the load balancer and
frees the address, then the `sentinel` and `otel-demo` namespaces (their disks go with them), then the cluster,
the address, the IAP grant and the SLO alerts. It ends by listing any disk, forwarding rule, address or VM
left and fails if there is one. If a window is never closed, the window reaper does the same within
10.5 hours; check it with the log query in `infra/README.md`.

What stays, at ~$0/month: the state bucket, budget, guard and reaper functions, VPC, Artifact Registry (3
newest images per name), Secret Manager, service accounts and the federation pool.

## When something fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Reauthentication failed` / 401 from Terraform | gcloud default account, or a token that expired mid-apply | `GCP_OWNER` set; the scripts force a fresh one-hour token before every apply; re-run |
| `... already exists` on rerun after an interrupted apply | Google finished creating it, Terraform never recorded it | `terraform import` it (e.g. `'google_container_node_pool.spot[0]' projects/<project>/locations/<zone>/clusters/sentinel/nodePools/spot`, with the same `-var`s as `up.sh`), then rerun |
| Pods in `ImagePullBackOff` | `deploy` points at a commit with no images (only if moved by hand) | Let CI move it: push to `main` and wait for `publish` |
| No Ingress, `up.sh` says the console stays private | IAP client not in Secret Manager | Step 3, then rerun `up.sh` (idempotent) |
| Certificate `Provisioning` after an hour | nip.io not resolving, or the address changed | `dig +short <host>` must return the address; rerun `up.sh` |
| Google sign-in shows `redirect_uri_mismatch` | Redirect URI missing on the client | Step 3.4 |
| SLO step retries for minutes | Span metrics not in Managed Prometheus yet | Normal for up to ~10 minutes |
| `down.sh` lists a forwarding rule or address | The Ingress was deleted with the cluster, not before | Wait for the reaper (one layer per 30 min) or delete `k8s2-*` pieces by hand, forwarding rules first |
| Billing disabled | The $45 cut-off fired | `infra/README.md` → *Turn billing back on*, only if credit is left |
