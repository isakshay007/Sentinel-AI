# Infrastructure

The whole cloud budget is one $50 education credit (ADR-0003). Nothing here may ever charge a card.

| Folder | What | Lifetime | Cost |
| --- | --- | --- | --- |
| `bootstrap/` | Project services, Terraform state bucket, $50 budget with alert emails, billing cut-off | Always on | ~$0/month (free tiers) |
| `budget_guard/` | Source of the cut-off function (Cloud Run function, Python) | Deployed by `bootstrap/` | ~$0 |
| `env/` (P2-T1) | GKE Autopilot, Artifact Registry, workloads | Up for a work window, then destroyed | Counts against the phase budget |

## Cost guard

- **Budget** `<project> credit`: $50 on this project, counting spend *before* the education credit
  (free tier and sustained-use discounts are subtracted). Emails at 25/50/75/90/100% go to the billing
  account admins and the project owners.
- **Cut-off at $45.** The budget publishes to Pub/Sub topic `budget-alerts` about every 30 minutes.
  The `budget-guard` function unlinks billing from the project once spend reaches `cut_off_usd`, which
  stops every paid service. $5 is headroom because billing data can lag by several hours.
- The function's service account holds only `roles/billing.projectManager` and `roles/browser` on this
  project. Notifications for other budgets or currencies are ignored (`budget_guard/guard.py`).

## Two Google logins

The project is owned by a personal Google account (the university workspace blocks student project
creation). The billing account belongs to the university login, which has `billing.projectManager` on the
project so it can link billing, and creates the budget. Terraform uses both:

```bash
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<project owner>)
export TF_VAR_billing_access_token=$(gcloud auth print-access-token --account=<billing admin>)
```

Tokens last an hour; re-export them if a long apply fails with 401.

## First run (once per project)

```bash
gcloud projects create <project> --account=<project owner>
gcloud projects add-iam-policy-binding <project> --member=user:<billing admin> \
  --role=roles/billing.projectManager --condition=None --account=<project owner>
gcloud billing projects link <project> --billing-account=<billing account> --account=<billing admin>
gcloud storage buckets create gs://<project>-tfstate --project=<project> --location=US-CENTRAL1 \
  --uniform-bucket-level-access --public-access-prevention --account=<project owner>

cd infra/bootstrap
cp terraform.tfvars.example terraform.tfvars   # fill in
terraform init -backend-config=bucket=<project>-tfstate
terraform apply                                # adopts the state bucket, creates the rest
```

If the budget fails with `USER_PROJECT_DENIED`, the new IAM grant hasn't propagated: wait a minute and
apply again.

## Test the cut-off

Do this after any change to the guard. It switches billing off for real, so run it with nothing running.

```bash
msg() { printf '{"budgetDisplayName":"<project> credit","costAmount":%s,"budgetAmount":50.0,"currencyCode":"USD"}' "$1"; }
gcloud pubsub topics publish budget-alerts --project=<project> --message="$(msg 10)"   # expect: below the cut-off
gcloud pubsub topics publish budget-alerts --project=<project> --message="$(msg 46)"   # expect: billing DISABLED
gcloud billing projects describe <project> --format='value(billingEnabled)'          # False
gcloud logging read 'jsonPayload.component="budget_guard"' --project=<project> --freshness=10m \
  --format='value(timestamp,severity,jsonPayload.message)'
```

Then turn billing back on (below).

## Turn billing back on

After a test, or after the cut-off fired and you have decided what to do:

```bash
gcloud billing projects link <project> --billing-account=<billing account> --account=<billing admin>
```

If the cut-off fired for real, the credit is nearly gone: destroy the environment layer first and do not
re-link unless there is credit left (Console → Billing → Credits).
