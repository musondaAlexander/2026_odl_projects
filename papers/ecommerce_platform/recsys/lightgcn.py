"""LightGCN (He et al., SIGIR 2020) — pure-NumPy implementation.

LightGCN ("Light Graph Convolution Network") simplifies the Graph Convolutional
Network for collaborative filtering by *removing* feature transformation and
nonlinear activation, keeping only neighbourhood aggregation on the user–item
bipartite interaction graph. The only trainable parameters are the layer-0
embeddings ``E0``; the K propagation layers are completely parameter-free.

Reference:  X. He, K. Deng, X. Wang, Y. Li, Y. Zhang, M. Wang.
            "LightGCN: Simplifying and Powering Graph Convolution Network for
            Recommendation." SIGIR 2020.

Why we can implement it without PyTorch / autograd
--------------------------------------------------
Light graph convolution is a *linear* operator. With the symmetrically
normalised bipartite adjacency

    A_hat = D^{-1/2} A D^{-1/2},   A = [[0, R], [R^T, 0]]

the embedding after k layers is ``E^(k) = A_hat^k E0`` and the final
layer-combined embedding (uniform weights alpha_k = 1/(K+1), as in the paper) is

    E_final = (1/(K+1)) * sum_{k=0..K} A_hat^k @ E0  =  P @ E0,

i.e. a *fixed* linear operator ``P`` applied to ``E0``. We pre-compute ``P``
once, so the whole forward pass is a single matrix product and the BPR gradient
w.r.t. ``E0`` has a closed form (``P`` is symmetric, so dL/dE0 = P @ dL/dE_final).
This is mathematically identical to the reference LightGCN with uniform layer
combination — the ``equivalence`` test in ``tests/test_lightgcn.py`` checks
``P @ E0`` against explicit layer-by-layer propagation.

This keeps the recommender a light, dependency-free (NumPy-only) job that trains
in seconds on SME-scale catalogues — matching the proposal's deployment scope —
while remaining a faithful graph neural network, not a cosine-similarity
heuristic.
"""
from __future__ import annotations

import numpy as np

__all__ = ["LightGCN"]


def _sigmoid(z: np.ndarray) -> np.ndarray:
    """Numerically stable logistic sigmoid."""
    out = np.empty_like(z, dtype=np.float64)
    pos = z >= 0
    out[pos] = 1.0 / (1.0 + np.exp(-z[pos]))
    ez = np.exp(z[~pos])
    out[~pos] = ez / (1.0 + ez)
    return out


def _log_sigmoid(z: np.ndarray) -> np.ndarray:
    """Stable log(sigmoid(z)) = -softplus(-z)."""
    return -np.logaddexp(0.0, -z)


class LightGCN:
    """LightGCN trained with BPR loss and Adam, in NumPy.

    Parameters
    ----------
    n_users, n_items : int
        Number of (contiguously indexed) users and items.
    dim : int
        Embedding dimensionality (paper default 64; 32 is ample for SME data).
    n_layers : int
        Number K of light graph-convolution layers.
    reg : float
        L2 regularisation coefficient on the layer-0 embeddings (BPR reg).
    lr : float
        Adam learning rate.
    seed : int
        RNG seed — training is fully deterministic given a seed.
    """

    def __init__(self, n_users: int, n_items: int, dim: int = 32, n_layers: int = 3,
                 reg: float = 1e-4, lr: float = 0.05, seed: int = 42):
        if n_users < 1 or n_items < 1:
            raise ValueError("n_users and n_items must be >= 1")
        self.n_users = int(n_users)
        self.n_items = int(n_items)
        self.n_nodes = self.n_users + self.n_items
        self.dim = int(dim)
        self.n_layers = int(n_layers)
        self.reg = float(reg)
        self.lr = float(lr)
        self.seed = int(seed)
        self.rng = np.random.default_rng(seed)

        # Trainable layer-0 embeddings (users stacked above items).
        # Small init keeps early BPR scores near 0 (well inside sigmoid's linear band).
        self.E0 = self.rng.normal(0.0, 0.1, size=(self.n_nodes, self.dim))

        self.P: np.ndarray | None = None          # linear propagation operator
        self.user_pos: list[set[int]] = [set() for _ in range(self.n_users)]
        self._edges: np.ndarray | None = None     # unique (user, item) positives
        self.history: list[float] = []

        # Adam state.
        self._m = np.zeros_like(self.E0)
        self._v = np.zeros_like(self.E0)
        self._t = 0

    # ------------------------------------------------------------------ graph
    def build_graph(self, user_idx: np.ndarray, item_idx: np.ndarray) -> None:
        """Build the symmetric-normalised adjacency and propagation operator P.

        ``user_idx`` / ``item_idx`` are equal-length arrays of observed
        interaction edges (item indices are 0-based within [0, n_items)).
        Repeated (user, item) pairs collapse to a single binary edge, as in the
        reference implementation (implicit feedback).
        """
        user_idx = np.asarray(user_idx, dtype=np.int64)
        item_idx = np.asarray(item_idx, dtype=np.int64)
        if user_idx.shape != item_idx.shape:
            raise ValueError("user_idx and item_idx must have the same length")

        edges = np.unique(np.stack([user_idx, item_idx], axis=1), axis=0)
        self._edges = edges
        self.user_pos = [set() for _ in range(self.n_users)]
        for u, i in edges:
            self.user_pos[int(u)].add(int(i))

        # Dense bipartite adjacency A (n_nodes x n_nodes); item nodes offset by n_users.
        A = np.zeros((self.n_nodes, self.n_nodes), dtype=np.float64)
        u_nodes = edges[:, 0]
        i_nodes = edges[:, 1] + self.n_users
        A[u_nodes, i_nodes] = 1.0
        A[i_nodes, u_nodes] = 1.0

        deg = A.sum(axis=1)
        d_inv_sqrt = np.zeros_like(deg)
        nz = deg > 0
        d_inv_sqrt[nz] = 1.0 / np.sqrt(deg[nz])
        A_hat = A * d_inv_sqrt[:, None] * d_inv_sqrt[None, :]   # D^-1/2 A D^-1/2

        # P = (1/(K+1)) * sum_{k=0..K} A_hat^k  (layer combination, uniform weights).
        P = np.eye(self.n_nodes, dtype=np.float64)
        acc = np.eye(self.n_nodes, dtype=np.float64)
        power = np.eye(self.n_nodes, dtype=np.float64)
        for _ in range(self.n_layers):
            power = power @ A_hat
            acc = acc + power
        P = acc / (self.n_layers + 1)
        self.P = P
        self.A_hat = A_hat

    # --------------------------------------------------------------- forward
    def _final_embeddings(self) -> np.ndarray:
        """E_final = P @ E0  (all node embeddings after layer combination)."""
        if self.P is None:
            raise RuntimeError("build_graph() must be called before forward pass")
        return self.P @ self.E0

    def propagate_explicit(self) -> np.ndarray:
        """Reference layer-by-layer propagation (for the equivalence test).

        Computes E_final by iterating E^(k) = A_hat @ E^(k-1) and averaging the
        K+1 layer outputs — the textbook LightGCN forward pass. Equal to
        ``_final_embeddings`` (P @ E0) up to floating point.
        """
        e = self.E0
        acc = e.copy()
        for _ in range(self.n_layers):
            e = self.A_hat @ e
            acc = acc + e
        return acc / (self.n_layers + 1)

    @property
    def embeddings(self) -> tuple[np.ndarray, np.ndarray]:
        """Return (user_embeddings, item_embeddings) after layer combination."""
        E = self._final_embeddings()
        return E[: self.n_users], E[self.n_users:]

    # ---------------------------------------------------------------- training
    def _sample_triples(self, batch_size: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Sample (user, positive item, negative item) triples for BPR."""
        edges = self._edges
        idx = self.rng.integers(0, len(edges), size=batch_size)
        users = edges[idx, 0]
        pos = edges[idx, 1]
        neg = np.empty(batch_size, dtype=np.int64)
        for b in range(batch_size):
            u = int(users[b])
            if len(self.user_pos[u]) >= self.n_items:
                # Degenerate: user interacted with every item — no true negative
                # exists. Pick any item (avoids an infinite rejection loop).
                neg[b] = int(self.rng.integers(0, self.n_items))
                continue
            j = int(self.rng.integers(0, self.n_items))
            while j in self.user_pos[u]:
                j = int(self.rng.integers(0, self.n_items))
            neg[b] = j
        return users.astype(np.int64), pos.astype(np.int64), neg

    def _bpr_grad(self, users: np.ndarray, pos: np.ndarray, neg: np.ndarray):
        """BPR mini-batch loss and the analytic gradient w.r.t. E0 (no update).

        Both the data term and the L2 reg term are mean-normalised by the batch
        size B, matching He et al. (2020)'s objective
            L = -mean ln σ(ŷ_ui - ŷ_uj) + (λ/B)·‖E0_batch‖²,
        so the effective regularisation equals the configured ``reg`` regardless
        of batch size or dataset size.
        """
        E = self._final_embeddings()
        u_node = users
        p_node = pos + self.n_users
        n_node = neg + self.n_users

        eu, ep, en = E[u_node], E[p_node], E[n_node]
        x = np.einsum("bd,bd->b", eu, ep) - np.einsum("bd,bd->b", eu, en)  # BPR margin
        B = len(users)
        loss = float(-np.mean(_log_sigmoid(x)))

        g = (-_sigmoid(-x) / B)[:, None]                  # dL/dx per sample

        # Gradient w.r.t. the *final* embeddings (scatter-add over shared nodes).
        grad_final = np.zeros_like(E)
        np.add.at(grad_final, u_node, g * (ep - en))
        np.add.at(grad_final, p_node, g * eu)
        np.add.at(grad_final, n_node, -g * eu)

        # Back-propagate through the linear operator: dL/dE0 = P^T @ grad_final
        # (P is symmetric, so P^T = P). L2 reg on the batch's layer-0 rows, /B.
        grad_E0 = self.P @ grad_final
        reg_grad = np.zeros_like(self.E0)
        np.add.at(reg_grad, u_node, self.E0[u_node])
        np.add.at(reg_grad, p_node, self.E0[p_node])
        np.add.at(reg_grad, n_node, self.E0[n_node])
        grad_E0 += (self.reg / B) * reg_grad
        return loss, grad_E0

    def _bpr_step(self, users: np.ndarray, pos: np.ndarray, neg: np.ndarray) -> float:
        """One Adam step on a BPR mini-batch. Returns the batch BPR loss."""
        loss, grad_E0 = self._bpr_grad(users, pos, neg)
        self._adam(grad_E0)
        return loss

    def _adam(self, grad: np.ndarray, b1: float = 0.9, b2: float = 0.999, eps: float = 1e-8) -> None:
        self._t += 1
        self._m = b1 * self._m + (1 - b1) * grad
        self._v = b2 * self._v + (1 - b2) * (grad * grad)
        m_hat = self._m / (1 - b1 ** self._t)
        v_hat = self._v / (1 - b2 ** self._t)
        self.E0 -= self.lr * m_hat / (np.sqrt(v_hat) + eps)

    def fit(self, user_idx: np.ndarray, item_idx: np.ndarray, epochs: int = 300,
            batch_size: int = 256, verbose: bool = False) -> list[float]:
        """Build the graph and train the layer-0 embeddings with BPR + Adam.

        Returns the per-epoch BPR loss history.
        """
        self.build_graph(user_idx, item_idx)
        n_edges = len(self._edges)
        steps = max(1, n_edges // batch_size)
        bs = min(batch_size, n_edges)
        self.history = []
        for ep in range(epochs):
            ep_loss = 0.0
            for _ in range(steps):
                u, p, n = self._sample_triples(bs)
                ep_loss += self._bpr_step(u, p, n)
            ep_loss /= steps
            self.history.append(ep_loss)
            if verbose and (ep % max(1, epochs // 10) == 0 or ep == epochs - 1):
                print(f"  epoch {ep + 1:4d}/{epochs}  BPR loss = {ep_loss:.4f}")
        return self.history

    # --------------------------------------------------------- recommendations
    def score_matrix(self) -> np.ndarray:
        """Full user x item preference score matrix  ŷ = E_u · E_i."""
        user_emb, item_emb = self.embeddings
        return user_emb @ item_emb.T

    def recommend_for_users(self, top_n: int = 10, exclude_seen: bool = True):
        """Top-N item indices + scores per user (optionally masking seen items)."""
        scores = self.score_matrix()
        if exclude_seen:
            for u in range(self.n_users):
                if self.user_pos[u]:
                    scores[u, list(self.user_pos[u])] = -np.inf
        n = min(top_n, self.n_items)
        recs = []
        for u in range(self.n_users):
            order = np.argsort(scores[u])[::-1][:n]
            order = [int(i) for i in order if np.isfinite(scores[u, i])]
            recs.append([(i, float(scores[u, i])) for i in order])
        return recs

    def item_item(self, top_n: int = 5):
        """Top-N most similar items per item by cosine over LightGCN item embeddings."""
        _, item_emb = self.embeddings
        norm = np.linalg.norm(item_emb, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        unit = item_emb / norm
        sim = unit @ unit.T
        np.fill_diagonal(sim, -np.inf)
        n = min(top_n, self.n_items - 1) if self.n_items > 1 else 0
        out = []
        for i in range(self.n_items):
            order = np.argsort(sim[i])[::-1][:n]
            out.append([(int(j), float(sim[i, j])) for j in order if np.isfinite(sim[i, j])])
        return out

    # ------------------------------------------------------------- evaluation
    def evaluate(self, test_user_items: dict[int, list[int]], k: int = 10) -> dict[str, float]:
        """Recall@K, Precision@K, NDCG@K averaged over users with held-out items.

        ``test_user_items`` maps user index -> list of held-out positive item
        indices. Training positives (``user_pos``) are masked out of ranking.
        """
        scores = self.score_matrix()
        recalls, precisions, ndcgs = [], [], []
        idcg_cache = {}
        for u, held in test_user_items.items():
            if not held:
                continue
            s = scores[u].copy()
            if self.user_pos[u]:
                s[list(self.user_pos[u])] = -np.inf
            topk = np.argsort(s)[::-1][:k]
            held_set = set(held)
            hits = [1 if int(i) in held_set else 0 for i in topk]
            n_hit = sum(hits)
            recalls.append(n_hit / len(held_set))
            precisions.append(n_hit / k)
            dcg = sum(h / np.log2(rank + 2) for rank, h in enumerate(hits))
            ideal = min(len(held_set), k)
            if ideal not in idcg_cache:
                idcg_cache[ideal] = sum(1 / np.log2(r + 2) for r in range(ideal))
            ndcgs.append(dcg / idcg_cache[ideal] if idcg_cache[ideal] > 0 else 0.0)
        n = max(1, len(recalls))
        return {
            f"recall@{k}": float(np.sum(recalls) / n),
            f"precision@{k}": float(np.sum(precisions) / n),
            f"ndcg@{k}": float(np.sum(ndcgs) / n),
            "n_eval_users": len(recalls),
        }


def popularity_baseline_eval(train_user_items: dict[int, set[int]],
                             test_user_items: dict[int, list[int]],
                             item_popularity: np.ndarray, k: int = 10) -> dict[str, float]:
    """Non-personalised popularity baseline (objective-3 comparison).

    Ranks every user by global item popularity, masking each user's training
    items, and reports the same Recall/Precision/NDCG@K metrics.
    """
    recalls, precisions, ndcgs = [], [], []
    idcg_cache = {}
    order_full = np.argsort(item_popularity)[::-1]
    for u, held in test_user_items.items():
        if not held:
            continue
        seen = train_user_items.get(u, set())
        ranked = [int(i) for i in order_full if int(i) not in seen][:k]
        held_set = set(held)
        hits = [1 if i in held_set else 0 for i in ranked]
        n_hit = sum(hits)
        recalls.append(n_hit / len(held_set))
        precisions.append(n_hit / k)
        dcg = sum(h / np.log2(rank + 2) for rank, h in enumerate(hits))
        ideal = min(len(held_set), k)
        if ideal not in idcg_cache:
            idcg_cache[ideal] = sum(1 / np.log2(r + 2) for r in range(ideal))
        ndcgs.append(dcg / idcg_cache[ideal] if idcg_cache[ideal] > 0 else 0.0)
    n = max(1, len(recalls))
    return {
        f"recall@{k}": float(np.sum(recalls) / n),
        f"precision@{k}": float(np.sum(precisions) / n),
        f"ndcg@{k}": float(np.sum(ndcgs) / n),
        "n_eval_users": len(recalls),
    }
