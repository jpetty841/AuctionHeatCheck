# Deployment & Operations Runbook

## Prerequisites

```bash
# Tools required
az --version          # Azure CLI 2.60+
func --version        # Azure Functions Core Tools v4
python --version      # 3.12+
pytest --version
```

## First-Time Deploy

### 1. Provision Azure resources

```bash
az login
az group create --name manheim-heat-rg --location eastus

az deployment group create \
  --resource-group manheim-heat-rg \
  --template-file infra/main.bicep \
  --parameters environment=prod \
  --parameters marketCheckApiKey="YOUR_KEY_HERE"
```

Outputs will show your Function App URL and storage account name.

### 2. Configure local environment

```bash
cp .env.example .env
# Fill in: MARKETCHECK_API_KEY, COSMOS_ENDPOINT, COSMOS_KEY,
#          AZURE_STORAGE_CONNECTION_STRING
```

### 3. Run tests

```bash
pip install -r requirements.txt
pytest tests/ -v
```

All 22 tests should pass before deploying.

### 4. Deploy function app

```bash
func azure functionapp publish manheimheatprod-func --python
```

---

## Weekly Workflow

### Monday/Tuesday — Upload run list

Upload your Manheim Nashville CSV to trigger scoring:

```bash
# Via Azure CLI
az storage blob upload \
  --account-name manheimheatdevstor \
  --container-name manheim-runlists \
  --name "20260409_manheim_nashville.csv" \
  --file ./runlists/20260409_manheim_nashville.csv

# Or via Azure Storage Explorer (GUI)
```

The blob trigger fires automatically within ~30 seconds. Scoring takes
roughly 1–3 minutes depending on how many unique make/models are in the run list
(each unique model = 2 Marketcheck API calls, run in parallel).

### Query scored results

```bash
# All vehicles, sorted by heat score
curl "https://manheimheatprod-func.azurewebsites.net/api/scores?date=2026-04-09&code=YOUR_FUNC_KEY"

# Hot trucks only
curl "https://...azurewebsites.net/api/scores?date=2026-04-09&segment=truck&min_score=80&code=..."

# Force rescore (after Marketcheck data refreshes)
curl -X POST "https://...azurewebsites.net/api/rescore?code=..." \
  -H "Content-Type: application/json" \
  -d '{"date": "2026-04-09", "blob_name": "20260409_manheim_nashville.csv"}'
```

---

## CSV Format

Manheim CSV exports vary slightly by auction. The normalizer handles
the most common column name variants. Minimum required columns:

| Column | Required | Notes |
|--------|----------|-------|
| VIN | Yes | Any standard 17-char VIN |
| Year | Yes | 4-digit model year |
| Make | Yes | |
| Model | Yes | |
| Mileage / Odometer | Yes | Commas OK (38,200) |
| MMR | Recommended | If absent, premium estimate is relative-only |
| Days in Inventory / Lot Days | Recommended | Key lot_age signal |
| CR Grade | Optional | Manheim condition 1.0–5.0 |

If your export uses different column names, add them to `COLUMN_ALIASES`
in `app/core/normalizer.py`.

---

## Scoring Tuning

All thresholds are environment variables — no code changes needed:

| Variable | Default | Meaning |
|----------|---------|---------|
| `SUPPLY_HOT_THRESHOLD_DAYS` | 25 | Regional supply below this = full 20pts |
| `SUPPLY_COLD_THRESHOLD_DAYS` | 60 | Above this = 0pts |
| `LOT_AGE_HOT_DAYS` | 14 | Consignment age below this = full 20pts |
| `LOT_AGE_COLD_DAYS` | 45 | Above this = 0pts |
| `NASHVILLE_RADIUS_MILES` | 100 | Marketcheck search radius |
| `SCORE_CACHE_TTL_HOURS` | 12 | Cosmos cache expiry |

Adjust via Azure Portal → Function App → Configuration → Application Settings,
or redeploy with updated Bicep parameters.

---

## Monitoring

- **Application Insights** — all function invocations, durations, failures
- **Log stream**: `az webapp log tail --name manheimheatprod-func --resource-group manheim-heat-rg`
- **Cosmos metrics** — RU consumption, cache hit rate in Azure Portal

### Expected performance
- CSV parse: < 1s for 500-row run list
- Marketcheck batch fetch: 15–45s for 50 unique models (parallel async)
- Total pipeline: 30–90s end-to-end
- HTTP score query: < 200ms (Cosmos read)

---

## Marketcheck Rate Limit Management

Standard tier: 10 req/sec, 10k req/day.

The client batches by make/model — a run list with 200 vehicles but only
40 unique models makes 80 API calls (40 stats + 40 history), not 400.
At 10 req/sec with asyncio concurrency, this completes in ~10 seconds.

If you hit 429s, increase `MARKETCHECK_MAX_RETRIES` and the backoff
in `app/services/marketcheck.py` is already exponential with jitter.
