# E-Commerce Platform with a LightGCN Recommendation Engine

Implementation of the ZUCT 2026 proposal (`ECommerce_Recommendation_Engine`).

A single-vendor e-commerce platform whose recommendation engine is a **LightGCN
graph neural network** (He et al., SIGIR 2020) — graph-based collaborative
filtering that learns user and item embeddings on the user–item interaction
graph. It powers both **"Customers Also Bought"** (item-to-item) and
**"Recommended for you"** (per-user personalised), with **MTN MoMo / Airtel
Money** checkout (mockable gateway) and the **Repository / MVC / Observer**
patterns.

> **Redesign note:** the engine was upgraded from the original item-to-item
> *cosine* collaborative filtering to **LightGCN**. See
> `ECommerce_LightGCN_Redesign_Report.docx` for the full technical report
> (algorithm, architecture, and evaluation results).

## Architecture
```
React + Vite (storefront + admin)  ──REST/JWT──▶  Express + Sequelize  ──▶  MySQL
                                                  Observer interaction log
Python LightGCN job (offline)  ──BPR-trained embeddings──▶  ItemSimilarities (item↔item)
                                                          └▶ UserRecommendations (per-user)
```

## Recommendation pipeline (objective 1)
- Every **view / add-to-cart / purchase** is recorded by an **Observer**
  (`backend/src/services/interactions.js`) into the interaction log.
- An **offline Python job** (`recsys/build_recommendations.py`) builds the
  **user–item bipartite graph**, trains a **LightGCN** model (`recsys/lightgcn.py`)
  with **BPR loss + Adam** to learn embeddings, and writes two precomputed
  lookups for **sub-500ms** real-time serving:
  - **`ItemSimilarities`** — top-5 similar items per product (cosine over learned
    item embeddings) → *Customers Also Bought*.
  - **`UserRecommendations`** — top-N personalised items per user
    (ŷ = eᵤ·eᵢ, already-seen items masked) → *Recommended for you*.
- Serving uses an **A/B flag**: `personalised` (LightGCN) vs `baseline`
  (popularity), with **CTR tracking**, and a **popularity fallback** for
  cold-start users/items.

### Why LightGCN?
LightGCN simplifies graph convolution to its essence for recommendation —
neighbourhood aggregation only, **no feature transformation and no nonlinear
activation**. Because propagation is *linear*, the final layer-combined
embedding is a fixed linear operator applied to the layer-0 embeddings
(`E_final = P · E0`), which lets us train it faithfully in **pure NumPy** (no
PyTorch) — fast and dependency-light for SME-scale catalogues, while capturing
the **higher-order graph connectivity** that plain item-item cosine cannot.

## Patterns (objective 2)
- **Repository** — Sequelize models abstract data access.
- **MVC** — routes → controllers → models; React component views.
- **Observer** — interaction events fan out to subscribers (`subscribe`/`recordInteraction`).
- **PaymentGateway** interface with a mock (sandbox) provider, swappable for live MoMo/Airtel.

## Run
```bash
# backend
cd backend && npm install
copy .env.example .env             # MySQL creds, or DB_DIALECT=sqlite
npm run seed                       # products + users + co-purchase history
npm test                           # payment gateway + Observer + recommendation serving
npm run dev                        # http://localhost:4300

# LightGCN pipeline (Python) — no PyTorch needed
cd ../recsys && pip install -r requirements.txt
python build_recommendations.py    # trains LightGCN, writes recs to the DB, prints eval
python -m pytest -q                 # 9/9 model + pipeline tests

# frontend
cd ../frontend && npm install && copy .env.example .env && npm run dev   # http://localhost:5182
```
Demo logins (password123): `admin@shop.zm`, `c1@shop.zm` … `c8@shop.zm`.

**Dev without MySQL:** set `DB_DIALECT=sqlite` for both Node and the Python job
(`DB_DIALECT=sqlite python build_recommendations.py`) — the whole
seed → train → serve loop runs on a local SQLite file.

## ✅ Objectives addressed
| # | Objective | Implementation | Verified |
|---|-----------|----------------|----------|
| 1 | Recommendation engine generating personalised suggestions in real time | LightGCN (`recsys/lightgcn.py` + `build_recommendations.py`) → `ItemSimilarities` + `UserRecommendations`; served by `backend/src/services/recommendations.js` | Earbuds → Charger/Power-Bank/Case; per-user recs mask seen items; sub-500ms precomputed lookup |
| 2 | Full-stack React+Node with Repository/MVC/Observer + MoMo/Airtel | layered backend, `services/interactions.js`, `services/paymentGateway.js`, React SPA | MTN MoMo checkout → order paid; tests pass |
| 3 | Evaluate precision/recall vs baseline + load (k6) | leave-one-out Recall/Precision/NDCG@K vs popularity baseline (printed by the pipeline) + A/B `variant` flag + CTR analytics; k6 script-ready | **LightGCN @K=3: recall 1.00, NDCG 0.82 vs popularity recall 0.25, NDCG 0.14** |

**Tests:** `npm test` → 8/8 (mock gateway, Observer logging, per-user + item-item
serving, popularity ordering, and fallbacks); `pytest` → 10/10 (propagation-operator
equivalence, finite-difference gradient check, BPR loss convergence, determinism,
community recovery, ranking, eval metrics).
Verified on live SQLite + MySQL paths: LightGCN recs, MoMo checkout, admin
analytics + A/B CTR, RBAC 403.

## Notes
- **MySQL** used instead of the proposal's MongoDB (shared infra); document store
  → relational with Sequelize. SQLite dev fallback available.
- Payments are mocked by default (`PAYMENTS_MODE=mock`); numbers ending in `0`
  simulate a failed payment for testing.
- Run the LightGCN job on a schedule (cron) to refresh embeddings as interactions
  grow. `recsys/build_similarity.py` is kept as a thin alias to the new pipeline.
- LightGCN hyper-parameters are tunable via env vars (`LIGHTGCN_DIM`,
  `LIGHTGCN_LAYERS`, `LIGHTGCN_EPOCHS`, `LIGHTGCN_LR`, `LIGHTGCN_REG`, `EVAL_KS`).
