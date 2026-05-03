# Bank Analyser

Gmail → Claude → SQLite → Prometheus → Grafana, running as a Kubernetes CronJob.

## Setup

### 1. Gmail OAuth token

You need a one-time interactive auth to generate the token the CronJob will use.

```bash
# Install deps locally
pip install google-auth-oauthlib google-api-python-client

# Run the helper script
python scripts/generate_gmail_token.py
```

This opens a browser, you approve access, and it writes `gmail-token.json` locally.
The token includes a refresh token so it never expires.

In the Google Cloud Console:
- Create a project → Enable Gmail API
- OAuth 2.0 credentials → Desktop App
- Download the `credentials.json`
- Scopes needed: `https://www.googleapis.com/auth/gmail.readonly`

### 2. Create Kubernetes secrets

```bash
kubectl create secret generic bank-analyser-secrets \
  --from-literal=anthropic-api-key=sk-... \
  --from-literal=activobank-sender=extratos@activobank.pt \
  --from-file=gmail-token.json=./gmail-token.json \
  -n bank-analyser
```

### 3. Update the image reference

Edit `k8s/manifests.yaml` and replace `YOUR_GITHUB_USER` with your GitHub username.

### 4. Deploy

```bash
kubectl apply -f k8s/manifests.yaml
```

### 5. Import Grafana dashboard

In Grafana → Dashboards → Import → paste `grafana/dashboard.json`.

Make sure your Prometheus is scraping the Pushgateway:
```yaml
# In your Prometheus config or ServiceMonitor
- job_name: pushgateway
  honor_labels: true
  static_configs:
    - targets: ['prometheus-pushgateway.monitoring:9091']
```

## Running manually

To trigger immediately without waiting for the cron schedule:

```bash
kubectl create job --from=cronjob/bank-analyser bank-analyser-manual -n bank-analyser
kubectl logs -f job/bank-analyser-manual -n bank-analyser
```

## Architecture

```
CronJob (2nd of every month, 09:00 Lisbon time)
  │
  ├── Gmail API (readonly)
  │     └── search: from:<sender> has:attachment filename:pdf
  │     └── skip already-processed message IDs (stored in SQLite)
  │
  ├── Claude API (claude-opus-4-6)
  │     └── PDF → structured JSON (transactions + summary + flags)
  │
  ├── SQLite on PVC
  │     └── statements + transactions tables
  │     └── idempotent: re-runs won't duplicate
  │
  └── Prometheus Pushgateway
        └── bank_monthly_income_eur{period}
        └── bank_monthly_expenses_eur{period}
        └── bank_monthly_category_eur{period, category}
        └── bank_monthly_flags_total{period}
```

## Metrics reference

| Metric | Labels | Description |
|--------|--------|-------------|
| `bank_monthly_income_eur` | `period` | Total credits |
| `bank_monthly_expenses_eur` | `period` | Total debits |
| `bank_monthly_category_eur` | `period`, `category` | Spend per category |
| `bank_monthly_flags_total` | `period` | Suspicious transaction count |

## Costs

| Item | Cost |
|------|------|
| CAX11 node | ~€3.79/mo |
| Claude API per statement | ~€0.05-0.10 |
| Gmail API | Free |
| **Total** | **~€4/mo** |
