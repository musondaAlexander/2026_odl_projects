"""Unit tests for the LightGCN model (pure NumPy).

Run from the recsys/ directory:  python -m pytest -q
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from lightgcn import LightGCN, popularity_baseline_eval, _log_sigmoid  # noqa: E402


def clustered_edges(seed=0, p=0.95):
    """Two well-separated communities: users {0,1,2}/items {0,1,2} and
    users {3,4,5}/items {3,4,5}."""
    rng = np.random.default_rng(seed)
    us, it = [], []
    for u, items in ((range(0, 3), range(0, 3)), (range(3, 6), range(3, 6))):
        for uu in u:
            for ii in items:
                if rng.random() < p:
                    us.append(uu); it.append(ii)
    return np.array(us), np.array(it)


def test_normalised_adjacency_and_P_are_symmetric():
    m = LightGCN(6, 6, dim=8, n_layers=3, seed=1)
    u, i = clustered_edges()
    m.build_graph(u, i)
    assert np.allclose(m.A_hat, m.A_hat.T, atol=1e-12)
    assert np.allclose(m.P, m.P.T, atol=1e-12)
    # Symmetric normalisation: connected nodes have entries in [0, 1].
    assert m.A_hat.min() >= 0.0 and m.A_hat.max() <= 1.0 + 1e-9


def test_propagation_operator_equals_explicit_layers():
    """P @ E0 must equal textbook layer-by-layer LightGCN propagation."""
    m = LightGCN(6, 6, dim=16, n_layers=3, seed=2)
    u, i = clustered_edges()
    m.build_graph(u, i)
    fast = m._final_embeddings()
    explicit = m.propagate_explicit()
    assert np.allclose(fast, explicit, atol=1e-12)


def test_bpr_gradient_matches_finite_difference():
    """The analytic dL/dE0 (BPR data term + L2 reg, back-propped through P) must
    match a central finite-difference gradient. This pins the gradient sign, the
    `P @ grad_final` back-prop, and the reg scaling — a bug in any of them (e.g.
    dropping the P multiply) would otherwise still pass the other tests."""
    m = LightGCN(6, 6, dim=5, n_layers=2, reg=1e-2, seed=3)
    u, i = clustered_edges()
    m.build_graph(u, i)
    users = np.array([0, 1]); pos = np.array([0, 1]); neg = np.array([3, 4])  # distinct nodes
    loss, grad = m._bpr_grad(users, pos, neg)

    P, nu, B = m.P, m.n_users, len(users)
    u_node, p_node, n_node = users, pos + nu, neg + nu
    nodes = np.concatenate([u_node, p_node, n_node])

    def objective(E0):
        E = P @ E0
        x = (np.einsum("bd,bd->b", E[u_node], E[p_node])
             - np.einsum("bd,bd->b", E[u_node], E[n_node]))
        data = -np.mean(_log_sigmoid(x))
        reg = (m.reg / (2 * B)) * np.sum(E0[nodes] ** 2)   # matches (reg/B)*E0 gradient
        return data + reg

    E0 = m.E0.copy(); eps = 1e-6
    numeric = np.zeros_like(E0)
    for a in range(E0.shape[0]):
        for b in range(E0.shape[1]):
            o = E0[a, b]
            E0[a, b] = o + eps; jp = objective(E0)
            E0[a, b] = o - eps; jm = objective(E0)
            E0[a, b] = o
            numeric[a, b] = (jp - jm) / (2 * eps)
    assert np.max(np.abs(numeric - grad)) < 1e-6


def test_bpr_loss_decreases():
    m = LightGCN(6, 6, dim=16, n_layers=3, seed=3)
    u, i = clustered_edges()
    hist = m.fit(u, i, epochs=150, batch_size=64)
    assert hist[-1] < hist[0]            # learned something
    assert hist[-1] < 0.2               # converged on separable data


def test_training_is_deterministic_given_seed():
    u, i = clustered_edges()
    a = LightGCN(6, 6, dim=16, n_layers=2, seed=7); a.fit(u, i, epochs=80, batch_size=64)
    b = LightGCN(6, 6, dim=16, n_layers=2, seed=7); b.fit(u, i, epochs=80, batch_size=64)
    ua, _ = a.embeddings; ub, _ = b.embeddings
    assert np.allclose(ua, ub, atol=1e-12)


def test_item_item_recovers_community_structure():
    m = LightGCN(6, 6, dim=16, n_layers=3, seed=4)
    u, i = clustered_edges()
    m.fit(u, i, epochs=200, batch_size=64)
    nbrs = m.item_item(top_n=2)
    # Item 0's nearest neighbours must come from its own community {1, 2}.
    assert {j for j, _ in nbrs[0]} <= {1, 2}
    assert {j for j, _ in nbrs[3]} <= {4, 5}


def test_recommendations_exclude_seen_items():
    m = LightGCN(6, 6, dim=16, n_layers=3, seed=5)
    u, i = clustered_edges()
    m.fit(u, i, epochs=120, batch_size=64)
    recs = m.recommend_for_users(top_n=6, exclude_seen=True)
    for user in range(6):
        rec_items = {it for it, _ in recs[user]}
        assert rec_items.isdisjoint(m.user_pos[user])


def test_embeddings_have_expected_shapes():
    m = LightGCN(4, 7, dim=12, n_layers=2, seed=6)
    m.build_graph(np.array([0, 1, 2, 3]), np.array([0, 1, 2, 3]))
    ue, ie = m.embeddings
    assert ue.shape == (4, 12) and ie.shape == (7, 12)
    assert m.score_matrix().shape == (4, 7)


def test_metrics_in_unit_range_and_beat_popularity():
    """On structured co-purchase data, LightGCN should rank held-out items at
    least as well as a non-personalised popularity baseline."""
    rng = np.random.default_rng(11)
    n_users, n_items = 12, 12
    # 3 communities of 4 users / 4 items each.
    pos = {u: set() for u in range(n_users)}
    for c in range(3):
        for u in range(c * 4, c * 4 + 4):
            for it in range(c * 4, c * 4 + 4):
                if rng.random() < 0.9:
                    pos[u].add(it)
    # leave-one-out
    train, test = {}, {}
    for u, items in pos.items():
        items = sorted(items)
        if len(items) >= 2:
            held = int(rng.choice(items))
            train[u] = set(i for i in items if i != held)
            test[u] = [held]
        else:
            train[u] = set(items)
    us = [u for u in train for _ in train[u]]
    it = [i for u in train for i in train[u]]
    m = LightGCN(n_users, n_items, dim=24, n_layers=3, seed=9)
    m.fit(np.array(us), np.array(it), epochs=300, batch_size=256)
    lg = m.evaluate(test, k=5)
    item_pop = np.zeros(n_items)
    for i in it:
        item_pop[i] += 1
    base = popularity_baseline_eval(train, test, item_pop, k=5)
    for key in (f"recall@5", f"precision@5", f"ndcg@5"):
        assert 0.0 <= lg[key] <= 1.0
        assert 0.0 <= base[key] <= 1.0
    assert lg["recall@5"] >= base["recall@5"]
    assert lg["recall@5"] > 0.0


def test_build_graph_validates_input():
    m = LightGCN(3, 3, dim=4, seed=0)
    with pytest.raises(ValueError):
        m.build_graph(np.array([0, 1]), np.array([0]))
