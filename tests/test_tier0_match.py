"""_core.tier0_match pairs a level's vectors (_screeners.cluster_tier0_candidates): a chunk of
neighbours at a time is scored, matched greedily and its left-overs placed by breaking a
pair, and the chunks' left-overs are matched once more. Checked against the numpy code it
replaced."""
import numpy as np
import pytest

from matchedfilter import _core


def _best_swap(scores, u, vs, w_arr, z_arr, floor):
    """The swap that pairs two unmatched nodes by breaking one matched pair.

    A matched pair (w, z) can be replaced by (u, w) and (v, z), or by (u, z) and (v, w),
    when both new pairs score at least ``floor``; the swap's gain is the two new scores'
    sum. For the unmatched node ``u`` this returns the swap of largest gain over the nodes
    ``vs``: of equal gains, the first v in ``vs``, for a v the swap with u on w's side
    before the one with u on z's side, and on a side the first pair.

    Parameters
    ----------
    scores : numpy.ndarray
        ``(m, m)`` symmetric pair scores.
    u : int
        The unmatched node being placed.
    vs : numpy.ndarray
        The other unmatched nodes it may be placed with, in the order they are tried.
    w_arr, z_arr : numpy.ndarray
        The matched pairs: pair ``e`` is ``(w_arr[e], z_arr[e])``.
    floor : float
        The least score a pair may have.

    Returns
    -------
    tuple or None
        ``(e, v, (a, b), (c, d))``: the pair ``e`` to replace by ``(a, b)``, which holds u,
        and the new pair ``(c, d)``, which holds v, each with its smaller node first; None
        when no swap exists.
    """
    if not vs.size:
        return None
    v_w = scores[np.ix_(vs, w_arr)]
    v_z = scores[np.ix_(vs, z_arr)]
    u_w, u_z = scores[u, w_arr], scores[u, z_arr]
    # the gain of each (v, pair) with u on w's side, and with u on z's side
    gain_w = np.where((u_w >= floor)[None, :] & (v_z >= floor), u_w[None, :] + v_z, -np.inf)
    gain_z = np.where((u_z >= floor)[None, :] & (v_w >= floor), u_z[None, :] + v_w, -np.inf)
    pair_w, pair_z = gain_w.argmax(axis=1), gain_z.argmax(axis=1)
    each = np.arange(vs.size)
    # per v: (best on w's side, best on z's side), then the first of the largest over all
    gains = np.stack([gain_w[each, pair_w], gain_z[each, pair_z]], axis=1).ravel()
    first = int(gains.argmax())
    if not gains[first] > -1.0:
        return None
    v = int(vs[first // 2])
    if first % 2 == 0:
        e = int(pair_w[first // 2])
        mine, theirs = int(w_arr[e]), int(z_arr[e])
    else:
        e = int(pair_z[first // 2])
        mine, theirs = int(z_arr[e]), int(w_arr[e])
    return e, v, (min(u, mine), max(u, mine)), (min(v, theirs), max(v, theirs))


def _match_chunk(sub_idx, U, v, Sr, Si, lags, floor, sizes, size_cap, swaps):
    """One chunk's pairs by the numpy code: lists (smaller index, larger, lag)."""
    m_c = int(sub_idx.size)
    if m_c < 2:
        return [], [], []
    U_c = U[sub_idx]
    best_rho2 = np.empty((m_c, m_c), dtype=np.float32)
    best_s = np.empty((m_c, m_c), dtype=np.int32)
    _core.tier0_pair_scores(np.ascontiguousarray(U_c.real), np.ascontiguousarray(U_c.imag), Sr, Si,
                            np.ascontiguousarray(v[sub_idx]), 0.0, best_rho2, best_s)
    if sizes is not None:
        sz_c = sizes[sub_idx]
        best_rho2[sz_c[:, None] + sz_c[None, :] > size_cap] = -1.0
    ri = np.arange(m_c)[:, None]
    if m_c > 9:
        top_cols = np.argpartition(-best_rho2, kth=7, axis=1)[:, :8]
        top_vals = best_rho2[ri, top_cols]
        ia_loc, kb_loc = np.nonzero(top_vals >= floor)
        ib_loc = top_cols[ia_loc, kb_loc]
        cand_r2 = top_vals[ia_loc, kb_loc]
    else:
        ia_loc, ib_loc = np.nonzero(best_rho2 >= floor)
        cand_r2 = best_rho2[ia_loc, ib_loc]
    if ia_loc.size == 0:
        return [], [], []
    used = np.zeros(m_c, dtype=bool)
    local_pairs = []
    for idx in np.argsort(-cand_r2, kind="stable"):
        a_l, b_l = int(ia_loc[idx]), int(ib_loc[idx])
        if used[a_l] or used[b_l]:
            continue
        used[a_l] = used[b_l] = True
        local_pairs.append((a_l, b_l) if a_l < b_l else (b_l, a_l))
    if sizes is None and m_c - 2 * len(local_pairs) >= 2 and local_pairs:
        sym_r2 = best_rho2 + best_rho2.T
        free_arr = np.flatnonzero(~used)
        w_arr = np.array([p[0] for p in local_pairs], dtype=np.int32)
        z_arr = np.array([p[1] for p in local_pairs], dtype=np.int32)
        uw_mat = (sym_r2[np.ix_(free_arr, w_arr)] >= floor).astype(np.float32)
        uz_mat = (sym_r2[np.ix_(free_arr, z_arr)] >= floor).astype(np.float32)
        aug_adj = np.triu(uw_mat @ uz_mat.T + uz_mat @ uw_mat.T, k=1)
        for idx_u in np.flatnonzero(np.any(aug_adj > 0.0, axis=1)):
            node_u = int(free_arr[idx_u])
            if used[node_u]:
                continue
            if not (np.any(sym_r2[node_u, w_arr] >= floor) or np.any(sym_r2[node_u, z_arr] >= floor)):
                continue
            later = free_arr[idx_u + 1:]
            best_swap = _best_swap(sym_r2, node_u, later[~used[later]], w_arr, z_arr, floor)
            if best_swap is not None:
                e_idx, node_v, e1, e2 = best_swap
                used[node_u] = used[node_v] = True
                local_pairs[e_idx] = e1
                local_pairs.append(e2)
                w_arr[e_idx], z_arr[e_idx] = e1
                w_arr, z_arr = np.append(w_arr, e2[0]), np.append(z_arr, e2[1])
                swaps.append(1)
    out_a, out_b, out_dl = [], [], []
    for a_l, b_l in local_pairs:
        ta, tb = int(sub_idx[a_l]), int(sub_idx[b_l])
        dl_ab = int(lags[best_s[a_l, b_l]])
        out_a.append(min(ta, tb))
        out_b.append(max(ta, tb))
        out_dl.append(dl_ab if ta < tb else -dl_ab)
    return out_a, out_b, out_dl


def _reference(order, U, v, Sr, Si, lags, floor, sizes, size_cap, chunk):
    """The numpy implementation the C++ routine replaced: (a, b, dl) lists, and the number of
    swaps it made."""
    a_list, b_list, dl_list, swaps = [], [], [], []
    paired = np.zeros(U.shape[0], dtype=bool)
    for start in range(0, order.size, chunk):
        ca, cb, cdl = _match_chunk(order[start:start + chunk], U, v, Sr, Si, lags, floor, sizes,
                                   size_cap, swaps)
        paired[ca] = True
        paired[cb] = True
        a_list += ca
        b_list += cb
        dl_list += cdl
    rem = order[~paired[order]]
    if rem.size >= 2:
        for start in range(0, rem.size, chunk):
            ca, cb, cdl = _match_chunk(rem[start:start + chunk], U, v, Sr, Si, lags, floor, sizes,
                                       size_cap, swaps)
            a_list += ca
            b_list += cb
            dl_list += cdl
    return a_list, b_list, dl_list, len(swaps)


def _setting(seed, nodes, K=64, R=4, spread=0.25):
    """Unit vectors in families of two to five alike members at lags of their own, in an
    order that keeps a family together; the coarse shifts in the order they are tried."""
    rng = np.random.default_rng(seed)
    k = np.arange(K)
    turn = np.exp((-2j * np.pi / 512) * (np.arange(-R, R + 1)[:, None] * k[None, :]))
    U = np.empty((nodes, K), np.complex64)
    at = 0
    while at < nodes:
        base = np.exp(1j * (rng.uniform(0, 2 * np.pi) + rng.uniform(20, 400) * (k / K) ** 2))
        for _ in range(min(int(rng.integers(2, 6)), nodes - at)):
            own = spread * (rng.standard_normal(K) + 1j * rng.standard_normal(K))
            x = (base + own) * turn[int(rng.integers(0, 2 * R + 1))]
            U[at] = x / np.sqrt(np.sum(np.abs(x) ** 2))
            at += 1
    v = rng.uniform(0.93, 1.0, nodes)
    order = np.arange(nodes, dtype=np.int64)
    for start in range(0, nodes - 8, 8):                 # shuffled a little, not sorted
        order[start:start + 8] = rng.permutation(order[start:start + 8])
    tried = [R] + [x for s in range(1, R + 1) for x in (R - s, R + s)]
    Sr = np.ascontiguousarray(turn[tried].real, dtype=np.float32)
    Si = np.ascontiguousarray(turn[tried].imag, dtype=np.float32)
    lags = np.ascontiguousarray(np.arange(-R, R + 1, dtype=np.int64)[tried])
    return order, U, v, Sr, Si, lags


def _run(order, U, v, Sr, Si, lags, floor, sizes, size_cap, chunk):
    a = np.empty(order.size // 2, np.int32)
    b = np.empty(order.size // 2, np.int32)
    dl = np.empty(order.size // 2, np.int64)
    n = _core.tier0_match(order, U, v, Sr, Si, lags, floor, sizes, size_cap, chunk, a, b, dl)
    return a[:n].tolist(), b[:n].tolist(), dl[:n].tolist()


@pytest.mark.parametrize("nodes, chunk", [(7, 48), (9, 48), (40, 48), (131, 48), (300, 64), (300, 192)])
def test_matches_the_numpy_implementation(nodes, chunk):
    swaps = 0
    for seed in range(6):
        setting = _setting([seed, nodes], nodes)
        want = _reference(*setting, 0.55, None, 2, chunk)
        assert _run(*setting, 0.55, None, 2, chunk) == want[:3]
        swaps += want[3]
        assert len(want[0]) >= nodes // 4                # the families pair up
        assert len(set(want[0]) | set(want[1])) == 2 * len(want[0])     # a node in one pair
    if nodes >= 40:
        assert swaps > 0                                 # left-overs were placed by a swap


@pytest.mark.parametrize("size_cap", [2, 4, 8])
def test_sizes_cap_what_may_pair(size_cap):
    """With sizes (a later pass: the nodes are clusters), two nodes pair only if their sizes
    sum to at most the cap, and no left-over is placed by a swap."""
    for seed in range(4):
        setting = _setting([seed, size_cap], 200)
        sizes = np.random.default_rng(seed).integers(1, 5, 200).astype(np.int32)
        want = _reference(*setting, 0.5, sizes, size_cap, 48)
        got = _run(*setting, 0.5, sizes, size_cap, 48)
        assert got == want[:3] and want[3] == 0
        assert all(sizes[a] + sizes[b] <= size_cap for a, b in zip(got[0], got[1]))
        if size_cap >= 4:
            assert got[0]


def test_equal_scores_are_taken_by_column():
    """Vectors that are copies of one another score the same against each other. numpy's
    order among a row's equal candidates was its partial sort's; the routine takes them by
    column, so the pairs are the same on every run and every machine."""
    order, U, v, Sr, Si, lags = _setting(3, 24)
    U[:] = U[0]
    v[:] = 1.0
    order = np.arange(24, dtype=np.int64)
    a, b, dl = _run(order, U, v, Sr, Si, lags, 0.5, None, 2, 48)
    assert (a, b) == (list(range(0, 24, 2)), list(range(1, 24, 2))) and not any(dl)


def test_rejects_what_it_cannot_index():
    order, U, v, Sr, Si, lags = _setting(5, 20)
    twice = order.copy()
    twice[1] = twice[0]
    for bad in ((twice, U), (order + 1, U), (order, U.astype(np.complex128))):
        with pytest.raises(ValueError):
            _run(bad[0], bad[1], v, Sr, Si, lags, 0.5, None, 2, 48)
    with pytest.raises(ValueError):
        _run(order, U, v, Sr, Si, lags, 0.5, np.ones(19, np.int32), 2, 48)


@pytest.mark.parametrize("length", [3, 97])
def test_pair_scores_permutation_nonmonotonic_and_odd_lengths(length):
    """PairScores energy-ordered permutation preserves exact scores on non-monotonic and odd-length bands."""
    import matchedfilter as mf

    mc, nsh = 14, 9
    k = np.arange(length, dtype=np.float64)
    # Multi-peak high-frequency spectrum (descending energy perm != identity).
    profile = 0.05 + np.exp(-0.5 * ((k - 0.72 * length) / max(1.0, 0.08 * length)) ** 2)
    profile += 0.6 * (k == (length - 1)).astype(np.float64)
    U = np.zeros((mc, length), dtype=np.complex64)
    v = np.ones(mc, dtype=np.float64)
    for t in range(mc):
        shift = (t % 4) - 1
        ph = 0.2 * (t // 4) * np.sin(0.3 * k) - (2.0 * np.pi * shift / max(length, 4)) * k
        vec = np.sqrt(profile) * np.exp(1j * ph)
        vec /= np.linalg.norm(vec)
        U[t] = vec.astype(np.complex64)
        v[t] = 1.0 + 0.03 * (t % 3)

    dls = np.arange(-4, 5, dtype=np.float64)
    shifts = np.exp((-2j * np.pi / max(length * 8, 32)) * (dls[:, None] * k[None, :])).astype(np.complex64)
    ur = np.ascontiguousarray(U.real, dtype=np.float32)
    ui = np.ascontiguousarray(U.imag, dtype=np.float32)
    sr = np.ascontiguousarray(shifts.real, dtype=np.float32)
    si = np.ascontiguousarray(shifts.imag, dtype=np.float32)

    exact = np.zeros((mc, mc), dtype=np.float64)
    U128 = U.astype(np.complex128)
    S128 = shifts.astype(np.complex128)
    for a in range(mc):
        for b in range(a + 1, mc):
            exact[a, b] = max(abs(np.vdot(U128[a], U128[b] * S128[s])) ** 2 for s in range(nsh))

    try:
        for target in mf.targets():
            mf.set_target(target)
            r2_0 = np.empty((mc, mc), dtype=np.float32)
            bs_0 = np.empty((mc, mc), dtype=np.int32)
            _core.tier0_pair_scores(ur, ui, sr, si, v, 0.0, r2_0, bs_0)
            np.testing.assert_allclose(r2_0, exact, rtol=0.0, atol=2e-5)

            r2_f = np.empty((mc, mc), dtype=np.float32)
            bs_f = np.empty((mc, mc), dtype=np.int32)
            _core.tier0_pair_scores(ur, ui, sr, si, v, 0.7, r2_f, bs_f)
            above = exact >= 0.7 + 1e-4
            np.testing.assert_allclose(r2_f[above], r2_0[above], rtol=0.0, atol=1e-6)
            assert np.all(bs_f[above] == bs_0[above])
            assert np.all(r2_f[exact < 0.7 - 1e-3] < 0.7)
    finally:
        mf.set_target(None)


@pytest.mark.parametrize("target", _core.targets())
@pytest.mark.parametrize("mc,length", [(1, 64), (2, 64), (15, 128), (16, 128), (17, 128), (33, 256), (65, 256)])
def test_pair_scores_liveness_across_targets_and_sizes(target, mc, length):
    """Per-(block, row) liveness pruning in ScoreBlocks matches exact complex dot products across ISAs."""
    import matchedfilter as mf

    mf.set_target(target)
    try:
        rng = np.random.default_rng(1200 + mc * 31 + length)
        base_u = (rng.standard_normal((mc, length)) + 1j * rng.standard_normal((mc, length))).astype(np.complex64)
        for i in range(mc):
            if i % 5 == 1 and i > 0:
                base_u[i] = (base_u[i - 1] + 0.05 * base_u[i]).astype(np.complex64)
        norms = np.sqrt(np.sum(base_u.real ** 2 + base_u.imag ** 2, axis=1))
        U = np.ascontiguousarray(base_u / norms[:, None], dtype=np.complex64)
        Ur = np.ascontiguousarray(U.real, dtype=np.float32)
        Ui = np.ascontiguousarray(U.imag, dtype=np.float32)
        k = np.arange(length, dtype=np.float64)
        lags = np.array([-4, -2, 0, 2, 4], dtype=np.float64)
        S = np.exp((-2j * np.pi / 1024) * (lags[:, None] * k[None, :])).astype(np.complex64)
        Sr = np.ascontiguousarray(S.real, dtype=np.float32)
        Si = np.ascontiguousarray(S.imag, dtype=np.float32)
        v = rng.uniform(0.88, 1.02, size=mc).astype(np.float64)
        if mc >= 6:
            v[5] = v[0] * 0.70

        for floor in (0.72, 0.0):
            out_r2 = np.empty((mc, mc), dtype=np.float32)
            out_s = np.empty((mc, mc), dtype=np.int32)
            _core.tier0_pair_scores(Ur, Ui, Sr, Si, v, float(floor), out_r2, out_s)

            B = U[:, None, :] * S[None, :, :]
            for a in range(mc):
                for b in range(a + 1, mc):
                    vmin, vmax = min(v[a], v[b]), max(v[a], v[b])
                    if vmin < 0.85 * vmax:
                        assert out_r2[a, b] == 0.0 and out_s[a, b] == 0
                        continue
                    dots = np.sum(np.conj(U[a])[None, :] * B[b], axis=1, dtype=np.complex128)
                    mag2 = np.abs(dots) ** 2
                    best_s = int(np.argmax(mag2))
                    best_v = float(mag2[best_s])
                    if best_v >= floor:
                        np.testing.assert_allclose(out_r2[a, b], best_v, rtol=5e-5, atol=5e-5)
                        assert int(out_s[a, b]) == best_s
                    else:
                        assert out_r2[a, b] < max(floor, 1e-4)
    finally:
        mf.set_target(None)


@pytest.mark.parametrize("target", _core.targets())
@pytest.mark.parametrize("length", [1, 3, 5, 7, 13, 64])
def test_tier0_pair_scores_edge_and_size_cap(target, length):
    """PairScores handles zero/trailing-zero bins and small lengths; tier0_match honors size_cap."""
    import matchedfilter as mf

    mf.set_target(target)
    try:
        mc, nsh = 10, 5
        rng = np.random.default_rng(5100 + length)
        ur = np.zeros((mc, length), dtype=np.float32)
        ui = np.zeros((mc, length), dtype=np.float32)
        sr = np.ones((nsh, length), dtype=np.float32)
        si = np.zeros((nsh, length), dtype=np.float32)
        v = np.ones(mc, dtype=np.float64)
        r2 = np.empty((mc, mc), dtype=np.float32)
        bs = np.empty((mc, mc), dtype=np.int32)

        # All-zero bins (eff_len == 0) must return zeros cleanly.
        _core.tier0_pair_scores(ur, ui, sr, si, v, 0.5, r2, bs)
        assert not np.any(r2)
        assert not np.any(bs)

        # Populate only the first half of bins (leaving trailing zero-energy bins) with normalized pairs.
        active = max(1, length // 2 + (length == 1))
        angles = np.linspace(0.0, 2.0 * np.pi, length, endpoint=False)
        for s in range(nsh):
            ph = np.exp(-1j * (s - 2) * angles)
            sr[s] = ph.real.astype(np.float32)
            si[s] = ph.imag.astype(np.float32)
        for b in range(mc):
            vec = np.zeros(length, dtype=np.complex64)
            raw = rng.standard_normal(active) + 1j * rng.standard_normal(active)
            raw /= np.linalg.norm(raw)
            vec[:active] = raw.astype(np.complex64)
            ur[b] = vec.real
            ui[b] = vec.imag
        floor = 0.25
        _core.tier0_pair_scores(ur, ui, sr, si, v, floor, r2, bs)

        U_c = ur.astype(np.complex128) + 1j * ui.astype(np.complex128)
        S_c = sr.astype(np.complex128) + 1j * si.astype(np.complex128)
        for a in range(mc):
            for b in range(a + 1, mc):
                scores = [abs(np.sum(np.conj(U_c[a]) * U_c[b] * S_c[s])) ** 2 for s in range(nsh)]
                want_s = int(np.argmax(scores))
                want_r = scores[want_s]
                if want_r >= floor:
                    np.testing.assert_allclose(r2[a, b], want_r, rtol=1e-4, atol=1e-4)
                    assert int(bs[a, b]) == want_s
                elif r2[a, b] >= floor:
                    pytest.fail(f"spurious score above floor: got {r2[a, b]} vs ref {want_r}")

        # tier0_match over >=18 nodes tests whole-vector (>16 lanes) dead-row pre-pruning + partial masking.
        nodes = 20
        u_same = np.repeat(U_c[:1].astype(np.complex64), nodes, axis=0)
        v_same = np.ones(nodes, dtype=np.float64)
        order = np.arange(nodes, dtype=np.int64)
        lags = np.arange(-2, 3, dtype=np.int64)
        sizes = np.full(nodes, 3, dtype=np.int32)
        sizes[16] = 2
        sizes[17] = 2
        out_a = np.empty(nodes // 2, dtype=np.int32)
        out_b = np.empty(nodes // 2, dtype=np.int32)
        out_dl = np.empty(nodes // 2, dtype=np.int64)
        cnt = _core.tier0_match(order, u_same, v_same, sr, si, lags, 0.5, sizes, 4, 24, out_a, out_b, out_dl)
        for i in range(cnt):
            assert int(sizes[out_a[i]]) + int(sizes[out_b[i]]) <= 4
        assert cnt == 1 and (int(out_a[0]), int(out_b[0])) == (16, 17)
    finally:
        mf.set_target(None)


@pytest.mark.parametrize("target", _core.targets())
@pytest.mark.parametrize("length", [29, 64])
def test_tier0_pair_scores_prefilter_and_all_pruned(target, length):
    """Sqrt-free stretch pruning matches floor=0 on pairs >= floor and exits cleanly when all pruned."""
    import matchedfilter as mf

    mf.set_target(target)
    try:
        mc = 34
        rng = np.random.default_rng(7100 + length)
        k = np.arange(length, dtype=np.float64)
        U = np.empty((mc, length), dtype=np.complex64)
        # Mix band-separated (magnitude-pruned) pairs and shifted coherent pairs.
        half = length // 2
        for b in range(mc):
            vec = np.zeros(length, dtype=np.complex128)
            if b % 3 == 0:
                vec[:half] = rng.standard_normal(half) + 1j * rng.standard_normal(half)
            elif b % 3 == 1:
                vec[half:] = rng.standard_normal(length - half) + 1j * rng.standard_normal(length - half)
            else:
                vec[:half] = (U[b - 2, :half] if b >= 2 else 1.0) + 0.08 * (
                    rng.standard_normal(half) + 1j * rng.standard_normal(half)
                )
            vec /= np.linalg.norm(vec)
            U[b] = vec.astype(np.complex64)
        lags = np.arange(-3, 4, dtype=np.float64)
        S = np.exp((-2j * np.pi / 256.0) * (lags[:, None] * k[None, :])).astype(np.complex64)
        Ur = np.ascontiguousarray(U.real, dtype=np.float32)
        Ui = np.ascontiguousarray(U.imag, dtype=np.float32)
        Sr = np.ascontiguousarray(S.real, dtype=np.float32)
        Si = np.ascontiguousarray(S.imag, dtype=np.float32)
        v = np.ones(mc, dtype=np.float64)

        r2_0 = np.empty((mc, mc), dtype=np.float32)
        bs_0 = np.empty((mc, mc), dtype=np.int32)
        _core.tier0_pair_scores(Ur, Ui, Sr, Si, v, 0.0, r2_0, bs_0)

        floor = 0.81
        r2_f = np.empty((mc, mc), dtype=np.float32)
        bs_f = np.empty((mc, mc), dtype=np.int32)
        _core.tier0_pair_scores(Ur, Ui, Sr, Si, v, floor, r2_f, bs_f)
        above = r2_0 >= floor
        assert np.any(above)
        np.testing.assert_array_equal(r2_f[above], r2_0[above])
        np.testing.assert_array_equal(bs_f[above], bs_0[above])
        assert np.all(r2_f[~above] < floor)

        # High floor that prunes every live pair satisfies < floor everywhere (and exits all-zero on Highway targets).
        _core.tier0_pair_scores(Ur, Ui, Sr, Si, v, 1.01, r2_f, bs_f)
        assert np.all(r2_f < 1.01)
        if target != "AVX":
            assert not np.any(r2_f)
            assert not np.any(bs_f)
    finally:
        mf.set_target(None)
