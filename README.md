# Manheim Nashville — Auction Heat Index

Python backend for scoring weekly Manheim consignments against regional dealer inventory data from the Marketcheck API. Deployed as an Azure Function App with Blob Storage for run list ingestion and Cosmos DB for score caching.

## Architecture

```
CSV upload (Blob Trigger)
        │
        ▼
┌─────────────────────┐
│  Azure Function App  │
│                     │
│  1. ingest_runlist  │  ← parses Manheim CSV, normalizes VINs
│  2. score_vehicles  │  ← fetches Marketcheck data, computes heat scores
│  3. http_scores     │  ← REST endpoint serving scored results to UI
└─────────────────────┘
        │               │
        ▼               ▼
  Cosmos DB          Blob Storage
  (scores cache)     (run lists, raw API responses)
```

## Scoring Model

Each vehicle is scored 0–100 across five signals (equal weight, 20pts each):

| Signal | Source | Hot = |
|---|---|---|
| Regional days supply | Marketcheck `/stats` | < 25 days |
| Consignment lot age | Manheim CSV | < 14 days |
| 30-day price trend | Marketcheck `/history` | Rising |
| Segment turn rate | Marketcheck `/stats` | < 20 days avg DOM |
| Search velocity | Marketcheck `/search` listing delta | Top quartile |

Score ≥ 80 → **Hot** (bid 6–12% above MMR)  
Score 65–79 → **Warm**  
Score 50–64 → **Neutral**  
Score 35–49 → **Cool**  
Score < 35 → **Cold** (pass or bid conservatively)

## Quickstart

```bash
pip install -r requirements.txt
cp .env.example .env          # fill in your keys
python -m pytest tests/
func start                    # Azure Functions Core Tools
```

## Project Structure

```
manheim_heat/
├── app/
│   ├── core/
│   │   ├── config.py         # settings from env vars
│   │   ├── scoring.py        # heat score engine
│   │   └── normalizer.py     # VIN/trim normalization
│   ├── models/
│   │   ├── vehicle.py        # Pydantic models
│   │   └── score.py          # score result models
│   ├── services/
│   │   ├── marketcheck.py    # Marketcheck API client
│   │   └── cosmos.py         # Cosmos DB cache layer
│   └── api/
│       └── schemas.py        # API response schemas
├── function_app.py           # Azure Function entrypoints
├── tests/
├── infra/
│   ├── main.bicep            # Azure IaC
│   └── parameters.json
├── requirements.txt
└── .env.example
```
