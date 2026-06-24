"""Offline recommendation pipeline — LightGCN graph neural collaborative filtering.

Replaces the previous item-to-item cosine job. Reads the Observer interaction
log, trains a LightGCN model (He et al., SIGIR 2020) on the user-item bipartite
graph, and writes TWO precomputed lookups back to the database for sub-500ms
real-time serving:

  * ItemSimilarities   — top-N similar items per product (cosine over LightGCN
                         item embeddings) → powers "Customers Also Bought".
  * UserRecommendations — top-N personalised items per user (ŷ = e_u · e_i,
                         seen items masked) → powers "Recommended for you".

It also runs a held-out evaluation (Recall/Precision/NDCG@K) comparing LightGCN
against a non-personalised popularity baseline (proposal objective 3) and saves
the embeddings + metrics to ``artifacts/``.

Usage:
    python build_recommendations.py            # reads backend/.env (DB_* / DATABASE_URL)
    DB_DIALECT=sqlite python build_recommendations.py   # dev: read the sqlite file

Env knobs (all optional): LIGHTGCN_DIM, LIGHTGCN_LAYERS, LIGHTGCN_EPOCHS,
LIGHTGCN_BATCH, LIGHTGCN_LR, LIGHTGCN_REG, TOP_N_ITEMS, TOP_N_USERS, EVAL_KS
(comma-separated cut-offs, e.g. "3,5,10"), RANDOM_SEED.
"""
import json
import os
import sys
from urllib.parse import quote_plus

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text

# Windows consoles default to cp1252; keep output ASCII-safe regardless.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lightgcn import LightGCN, popularity_baseline_eval  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.join(HERE, "..", "backend")

TOP_N_ITEMS = int(os.getenv("TOP_N_ITEMS", "5"))   # similar items per product
TOP_N_USERS = int(os.getenv("TOP_N_USERS", "10"))  # personalised items per user
# Accept either EVAL_KS (preferred, comma-separated) or a single EVAL_K.
EVAL_KS = [int(k) for k in os.getenv("EVAL_KS", os.getenv("EVAL_K", "3,5,10")).split(",")]
SEED = int(os.getenv("RANDOM_SEED", "42"))


def _read_env():
    env = {}
    env_path = os.path.join(BACKEND, ".env")
    if os.path.exists(env_path):
        for line in open(env_path):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                env[k] = v
    return env


def db_url():
    """Build a SQLAlchemy URL, supporting both MySQL (prod) and SQLite (dev)."""
    if os.getenv("DATABASE_URL"):
        return os.getenv("DATABASE_URL")
    env = _read_env()
    dialect = os.getenv("DB_DIALECT", env.get("DB_DIALECT", "mysql"))
    if dialect == "sqlite":
        storage = os.getenv("SQLITE_STORAGE", env.get("SQLITE_STORAGE", "./ecommerce.dev.sqlite"))
        path = storage if os.path.isabs(storage) else os.path.abspath(os.path.join(BACKEND, storage))
        return f"sqlite:///{path}"
    host = env.get("DB_HOST", "localhost"); port = env.get("DB_PORT", "3306")
    name = env.get("DB_NAME", "ecommerce"); user = env.get("DB_USER", "root")
    pwd = quote_plus(env.get("DB_PASSWORD", ""))
    return f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{name}"


def load_interactions(engine):
    df = pd.read_sql(
        "SELECT UserId AS user_id, ProductId AS product_id, type FROM Interactions", engine
    )
    # LightGCN needs identified users; drop guest (null-user) interactions.
    df = df.dropna(subset=["user_id"])
    df["user_id"] = df["user_id"].astype(int)
    df["product_id"] = df["product_id"].astype(int)
    return df


def build_index(values):
    uniq = sorted(set(int(v) for v in values))
    to_idx = {v: i for i, v in enumerate(uniq)}
    return uniq, to_idx


def leave_one_out_split(pos_by_user, rng):
    """Hold out one random positive item for each user with >= 2 distinct items."""
    test = {}
    train = {u: set(items) for u, items in pos_by_user.items()}
    for u, items in pos_by_user.items():
        if len(items) >= 2:
            held = int(rng.choice(sorted(items)))
            train[u].discard(held)
            test[u] = [held]
    return train, test


def edges_from(pos_by_user):
    us, it = [], []
    for u, items in pos_by_user.items():
        for i in items:
            us.append(u); it.append(i)
    return np.array(us, dtype=np.int64), np.array(it, dtype=np.int64)


def train_model(n_users, n_items, user_idx, item_idx, verbose=False):
    model = LightGCN(
        n_users, n_items,
        dim=int(os.getenv("LIGHTGCN_DIM", "32")),
        n_layers=int(os.getenv("LIGHTGCN_LAYERS", "3")),
        reg=float(os.getenv("LIGHTGCN_REG", "1e-4")),
        lr=float(os.getenv("LIGHTGCN_LR", "0.05")),
        seed=SEED,
    )
    model.fit(
        user_idx, item_idx,
        epochs=int(os.getenv("LIGHTGCN_EPOCHS", "400")),
        batch_size=int(os.getenv("LIGHTGCN_BATCH", "1024")),
        verbose=verbose,
    )
    return model


def main():
    engine = create_engine(db_url())
    print(f"LightGCN pipeline -> {engine.url.render_as_string(hide_password=True)}")
    df = load_interactions(engine)
    if df.empty:
        print("No (identified-user) interactions yet. Seed the DB and generate activity first.")
        sys.exit(0)

    users, user_to_idx = build_index(df["user_id"])
    items, item_to_idx = build_index(df["product_id"])
    n_users, n_items = len(users), len(items)
    print(f"Graph: {n_users} users, {n_items} items, {len(df)} interactions "
          f"({df.drop_duplicates(['user_id', 'product_id']).shape[0]} unique edges).")

    pos_by_user = {}
    for _, r in df.iterrows():
        u = user_to_idx[int(r["user_id"])]; i = item_to_idx[int(r["product_id"])]
        pos_by_user.setdefault(u, set()).add(i)

    # ---- Held-out evaluation vs popularity baseline (objective 3) -----------
    # Leave-one-out per user, full-catalogue ranking, reported across several K
    # (smaller K is more discriminating on small catalogues).
    metrics = None
    rng = np.random.default_rng(SEED)
    train_pos, test_pos = leave_one_out_split(pos_by_user, rng)
    if test_pos:
        tu, ti = edges_from(train_pos)
        eval_model = train_model(n_users, n_items, tu, ti)
        item_pop = np.zeros(n_items)
        for i in ti:
            item_pop[i] += 1
        ks = sorted({k for k in EVAL_KS if 1 <= k < n_items} or {min(5, n_items - 1)})
        by_k = {}
        print(f"\nEvaluation on {len(test_pos)} held-out users (leave-one-out):")
        print(f"  {'K':>3} | {'model':<11} | recall  precision  ndcg")
        print(f"  {'-'*3}-+-{'-'*11}-+-{'-'*26}")
        for k in ks:
            lg = eval_model.evaluate(test_pos, k=k)
            bl = popularity_baseline_eval(train_pos, test_pos, item_pop, k=k)
            by_k[str(k)] = {"lightgcn": lg, "popularity_baseline": bl}
            print(f"  {k:>3} | {'LightGCN':<11} | {lg[f'recall@{k}']:.4f}   "
                  f"{lg[f'precision@{k}']:.4f}    {lg[f'ndcg@{k}']:.4f}")
            print(f"  {k:>3} | {'Popularity':<11} | {bl[f'recall@{k}']:.4f}   "
                  f"{bl[f'precision@{k}']:.4f}    {bl[f'ndcg@{k}']:.4f}")
        metrics = {"protocol": "leave-one-out, full-catalogue ranking",
                   "n_test_users": len(test_pos), "n_users": n_users, "n_items": n_items,
                   "by_k": by_k}

    # ---- Production model: train on ALL interactions ------------------------
    print("\nTraining production model on full interaction history...")
    fu, fi = edges_from({u: items for u, items in pos_by_user.items()})
    model = train_model(n_users, n_items, fu, fi, verbose=True)

    # Item-to-item similarities (Customers Also Bought).
    ii = model.item_item(top_n=TOP_N_ITEMS)
    sim_rows = []
    for i, neighbours in enumerate(ii):
        for rank, (j, score) in enumerate(neighbours):
            if score <= 0:
                continue
            sim_rows.append({"productId": int(items[i]), "similarProductId": int(items[j]),
                             "score": float(round(score, 6)), "rank": rank + 1})

    # Per-user personalised recommendations (Recommended for you).
    recs = model.recommend_for_users(top_n=TOP_N_USERS, exclude_seen=True)
    user_rows = []
    for u, ranked in enumerate(recs):
        for rank, (i, score) in enumerate(ranked):
            user_rows.append({"userId": int(users[u]), "productId": int(items[i]),
                              "score": float(round(score, 6)), "rank": rank + 1})

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM ItemSimilarities"))
        if sim_rows:
            conn.execute(text(
                "INSERT INTO ItemSimilarities (productId, similarProductId, score, `rank`) "
                "VALUES (:productId, :similarProductId, :score, :rank)"), sim_rows)
        # UserRecommendations table is created by the backend's Sequelize sync.
        conn.execute(text("DELETE FROM UserRecommendations"))
        if user_rows:
            conn.execute(text(
                "INSERT INTO UserRecommendations (userId, productId, score, `rank`) "
                "VALUES (:userId, :productId, :score, :rank)"), user_rows)

    # ---- Artifacts (embeddings + metrics) for inspection / the report -------
    art_dir = os.path.join(HERE, "artifacts")
    os.makedirs(art_dir, exist_ok=True)
    user_emb, item_emb = model.embeddings
    np.savez(os.path.join(art_dir, "embeddings.npz"),
             user_ids=np.array(users), item_ids=np.array(items),
             user_emb=user_emb, item_emb=item_emb)
    if metrics is not None:
        with open(os.path.join(art_dir, "metrics.json"), "w") as f:
            json.dump(metrics, f, indent=2)

    print(f"\nLightGCN pipeline complete:")
    print(f"  wrote {len(sim_rows)} item-item similarities for {n_items} products")
    print(f"  wrote {len(user_rows)} personalised recommendations for {n_users} users")
    print(f"  artifacts -> {os.path.relpath(art_dir, HERE)}/embeddings.npz" +
          (", metrics.json" if metrics else ""))


if __name__ == "__main__":
    main()
