"""Shared screeners: one coarse vector that screens a group of alike templates in place of
each template's own.

A leaf bank's templates over a first band are paired, then merged into groups of up to 16,
each with a screener every member overlaps well (cluster_tier0_candidates); a group's
members can be paired again at the next band (cluster_tier1_from_tier0). The compiled
routines do the work (_core.tier0_match, tier0_pair_level, tier0_pass, tier0_pairs_within;
src/tier0_*.cc); this module prepares the band's vectors for them and packs what they
return. The planner prices a chain with the screeners' retentions (gatechain.choose_chain)."""
import math
from collections import OrderedDict
from typing import NamedTuple, Optional

import numpy as np

from . import _core
from ._gatedraws import _band_slice, _norm_profile


class Tier0Cluster(NamedTuple):
    """Precomputed Tier-0 coarse screener bank and calibration parameters. The thresholds
    are solved for one retention, alpha (from the members' mean less half their spread);
    member_alphas holds each template's own, which tools/fdr_audit.py --bank models a plan's
    dismissal with. A Tier-1 sub-screener bank (cluster_tier1_from_tier0) has the same form,
    with alpha its members' smallest retention."""
    specs: np.ndarray
    offsets: np.ndarray
    members: np.ndarray
    lag_pad: int
    ratio: float
    alpha: float
    member_alphas: Optional[np.ndarray] = None


class _BandSetup(NamedTuple):
    """A bank's templates over one band, as the shared-screener code works on them."""
    nt: int                    # templates
    k_lo: int                  # the band's first fine bin
    length: int                # its bins
    C: np.ndarray              # (nt, length) complex128: the band's bins over sqrt(its power)
    W: np.ndarray              # (length,) float64 weights of the inner product
    v: np.ndarray              # (nt,) each template's variance, sum_k W |C|^2
    valid: np.ndarray          # (nt,) bool, v > 0
    inv_sqrt_v: np.ndarray     # (nt,) 1 / sqrt(v), 0 where not valid
    U64: np.ndarray            # (nt, length) complex64 unit vectors, C sqrt(W) / sqrt(v)
    WC64: np.ndarray           # (nt, length) complex64 W C / sqrt(v)
    W32: np.ndarray            # (length,) float32 W
    R: int                     # fine samples a coarse one, n / band
    s_step: int                # lags between coarse shifts
    exp_all: np.ndarray        # (2 R + 1, length) complex128: lag d turns a vector by row d + R
    exp_all64: np.ndarray      # the same, complex64
    dls: np.ndarray            # the coarse shifts' lags, ascending
    dls_ord: np.ndarray        # the same from 0 outwards, the order they are tried in
    Sr: np.ndarray             # (shifts, length) float32, the coarse shifts' real parts ...
    Si: np.ndarray             # ... and imaginary parts, in that order
    sqrt_W: np.ndarray         # (length,) float64 sqrt(W)
    order: np.ndarray          # the valid templates by mean in-band frequency, a stable order
    shifts64: np.ndarray       # (shifts, length) complex64, the coarse shifts by lag


#: A band's lag tables (_lag_tables), by (n, first bin, end bin): they depend on nothing else,
#: and every bank's clustering at the band reads the same. Read-only; the most recent kept.
_LAG_TABLES = OrderedDict()
_LAG_TABLES_MAX = 64


def _lag_tables(n, k_lo, k_hi, band):
    """The lag tables of the band of bins k_lo .. k_hi - 1 of n, coarse sample n / band:
    (R, s_step, exp_all, exp_all64, dls, dls_ord, Sr, Si, shifts64, shifts_tr, shifts_ti,
    exp_all_r, exp_all_i), read-only and shared."""
    key = (int(n), int(k_lo), int(k_hi), int(band))
    hit = _LAG_TABLES.get(key)
    if hit is not None:
        _LAG_TABLES.move_to_end(key)
        return hit
    # Lags -R .. R, and the coarse shifts among them from lag 0 outwards (of two as far from
    # 0, the negative first)
    R = n // band
    s_step = max(1, R // 8)
    all_dls = np.arange(-R, R + 1, dtype=np.int64)
    k_idx = np.arange(k_lo, k_hi, dtype=np.float64)
    exp_all = np.exp((-2j * np.pi / n) * (all_dls[:, None] * k_idx[None, :]))
    exp_all64 = exp_all.astype(np.complex64)
    dls = all_dls[::s_step]
    order = np.argsort(np.abs(dls), kind="stable")
    shifts_ord = exp_all64[::s_step][order]
    shifts64 = np.ascontiguousarray(exp_all64[::s_step])
    nsh = shifts64.shape[0]
    nshp = ((nsh + 15) // 16) * 16
    length = int(k_hi - k_lo)
    shifts_tr = np.zeros((length, nshp), dtype=np.float32)
    shifts_ti = np.zeros((length, nshp), dtype=np.float32)
    shifts_tr[:, :nsh] = shifts64.real.T
    shifts_ti[:, :nsh] = shifts64.imag.T
    exp_all_r = np.ascontiguousarray(exp_all64.real, dtype=np.float32)
    exp_all_i = np.ascontiguousarray(exp_all64.imag, dtype=np.float32)
    hit = (R, s_step, exp_all, exp_all64, dls, dls[order],
           np.ascontiguousarray(shifts_ord.real, dtype=np.float32),
           np.ascontiguousarray(shifts_ord.imag, dtype=np.float32),
           shifts64, shifts_tr, shifts_ti, exp_all_r, exp_all_i)
    for a in hit[2:]:
        a.flags.writeable = False
    _LAG_TABLES[key] = hit
    while len(_LAG_TABLES) > _LAG_TABLES_MAX:
        _LAG_TABLES.popitem(last=False)
    return hit


def _band_setup(spectra, power, n, band, k0):
    """The templates of `spectra` over the band of `band` bins at offset `k0`, weighted by the
    profile `power` over the templates' mean power there, with the lag tables the pair
    scoring and the lag refinement read; None where the band holds nothing to work on.

    Parameters
    ----------
    spectra : array_like
        ``(nt, bins)`` complex template spectra.
    power : array_like
        Expected filter-output power of length ``n``.
    n, band, k0 : int
        Block length, the band's transform length (it divides ``n``, below ``n // 2``), and
        the band's starting bin.

    Returns
    -------
    _BandSetup or None
    """
    H = np.asarray(spectra)
    if H.ndim != 2 or H.shape[0] < 2 or band < 1 or band >= n // 2 or n % band != 0:
        return None
    nt = int(H.shape[0])
    p = _norm_profile(np.asarray(power, dtype=np.float32), n)
    k_lo, k_hi = _band_slice(n, band, k0)
    length = k_hi - k_lo
    if length <= 0 or k_hi > H.shape[1]:
        return None
    p_band = p[k_lo:k_hi]
    total = float(p_band.sum())
    if total <= 0.0:
        return None
    # Scale-free inverse-PSD weights W_k from the profile over the templates' mean |H[k]|^2,
    # the templates' variances under them and their unit vectors (_core.tier0_band and
    # tier0_units, src/tier0_prep.cc: the numpy code they replaced, operation for operation)
    H_band = np.ascontiguousarray(H[:, k_lo:k_hi], dtype=np.complex128)
    C = np.empty((nt, length), dtype=np.complex128)
    W = np.empty(length, dtype=np.float64)
    v = np.empty(nt, dtype=np.float64)
    valid = np.empty(nt, dtype=np.bool_)
    inv_sqrt_v = np.empty(nt, dtype=np.float64)
    sqrt_W = np.empty(length, dtype=np.float64)
    WC64 = np.empty((nt, length), dtype=np.complex64)
    if _core.tier0_band(H_band, np.ascontiguousarray(p_band, dtype=np.float64),
                        1.0 / math.sqrt(total), C, W, v, valid.view(np.uint8), inv_sqrt_v,
                        sqrt_W, WC64) != 0:
        return None
    U64 = np.empty((nt, length), dtype=np.complex64)
    order = np.empty(nt, dtype=np.int64)
    count = _core.tier0_units(C, v, valid.view(np.uint8), sqrt_W, k_lo, inv_sqrt_v, U64, order)
    R, s_step, exp_all, exp_all64, dls, dls_ord, Sr, Si, shifts64 = _lag_tables(n, k_lo, k_hi, band)[:9]
    return _BandSetup(nt, k_lo, length, C, W, v, valid, inv_sqrt_v, U64, WC64, W.astype(np.float32),
                      R, s_step, exp_all, exp_all64, dls, dls_ord, Sr, Si, sqrt_W, order[:count],
                      shifts64)


def _band_slots(vectors, band, k0, k_lo):
    """Band vectors (rows of the band's bins from `k_lo` up) in the `band` slots the coarse
    transform reads them from: as they are for a band at 0, wrapped for a band at `k0`."""
    length = vectors.shape[1]
    out = np.zeros((vectors.shape[0], band), dtype=np.complex64)
    if k0 <= 0:
        out[:, :length] = vectors
    else:
        first_slot = k_lo & (band - 1)
        first = min(length, band - first_slot)
        if first > 0:
            out[:, first_slot:first_slot + first] = vectors[:, :first]
        if length > first:
            out[:, :length - first] = vectors[:, first:]
    return out


def _unwrap_band_slots(specs, band, k0, k_lo, length):
    """Unwrap slot-aligned screener spectra ``(nc, band)`` back into ``(nc, length)`` bins."""
    if k0 <= 0:
        return np.ascontiguousarray(specs[:, :length], dtype=np.complex64)
    out = np.empty((specs.shape[0], length), dtype=np.complex64)
    first_slot = k_lo & (band - 1)
    first = min(length, band - first_slot)
    if first > 0:
        out[:, :first] = specs[:, first_slot:first_slot + first]
    if length > first:
        out[:, first:] = specs[:, :length - first]
    return out


def cluster_tier0_candidates(spectra, power, n, band, k0=0, rho_min=0.90, max_arity=4,
                             pass2=None):
    """Build hierarchical Tier-0 screener banks up to ``max_arity`` (``k <= 2, 4, 8, 16``).

    Parameters
    ----------
    spectra : array_like
        Complex frequency-domain template bank of shape ``(nt, k_bins)``.
    power : array_like
        Expected nonnegative filter-output power profile of length ``n``.
    n : int
        Full fine FFT block length.
    band : int
        Tier-0 coarse FFT band length ``b0`` (must divide ``n`` and be ``< n // 2``).
    k0 : int, optional
        Starting fine bin offset of Tier 0 (default ``0``).
    rho_min : float, optional
        Minimum PSD-weighted in-band coherence required to merge a Pass-1 pair (default ``0.90``).
    max_arity : int, optional
        Maximum cluster arity in ``2 .. 16`` (default ``4``).
    pass2 : callable, optional
        Called with the preceding pass's ``Tier0Cluster`` before each pass ``>= 2``; further
        passes run only when it returns True (default ``None``: always).

    Returns
    -------
    tuple of (Tier0Cluster or None, ...)
        Candidate ``Tier0Cluster`` tuple across hierarchical passes (2-tuple ``(cl_k2, cl_k4)``
        when ``max_arity <= 4``, 3-tuple up to ``k <= 8``, 4-tuple up to ``k <= 16``).
    """
    n, b0, k0 = int(n), int(band), int(k0)
    cap_arity = int(max_arity)
    if cap_arity < 2:
        raise ValueError("max_arity must be >= 2")
    cap_arity = min(cap_arity, 16)
    # At least 2 output slots so max_arity=2 preserves the (cl_k2, None) 2-tuple contract
    num_slots = max(2, int(math.ceil(math.log2(cap_arity))))
    empty_ret = (None,) * num_slots
    setup = _band_setup(spectra, power, n, b0, k0)
    if setup is None or np.count_nonzero(setup.valid) < 2:
        return empty_ret
    (nt, k_lo, length, C, W, v, _, inv_sqrt_v, U64, WC64, W32, R, s_step, exp_all, exp_all64,
     dls, dls_ord, Sr, Si, sqrt_W, perm, _) = setup
    shifts_tr, shifts_ti, exp_all_r, exp_all_i = _lag_tables(n, k_lo, k_lo + length, b0)[9:]
    exp_ri = (exp_all_r, exp_all_i)
    # the valid templates are taken in order of mean in-band frequency (setup.order), so that
    # neighbours fall in one L1/L2 chunk
    coarse_scale = 0.90 if s_step > 1 else 1.0
    coarse_rho_floor = float(rho_min) * coarse_scale
    floor2 = coarse_rho_floor * coarse_rho_floor
    stage1_floor2_p1 = (min(0.98, float(rho_min) + 0.05) * coarse_scale) ** 2

    l2_b = int(_core.l2_bytes()) or 262144
    l2_chunk = max(48, min(96, ((l2_b * 3 // 4) // (16 * max(length, 1)) // 16) * 16))
    stage1_chunk = min(64, l2_chunk)
    stage2_chunk = l2_chunk
    match_lags = np.ascontiguousarray(dls_ord, dtype=np.int64)
    nsh_total = int(Sr.shape[0])
    stage1_nsh = min(3, nsh_total)
    Sr_s1 = Sr[:stage1_nsh]
    Si_s1 = Si[:stage1_nsh]
    lags_s1 = match_lags[:stage1_nsh]

    def _run_chunked_matching(order_idx, U_arr, v_arr, f2_floor, sizes=None, size_cap=2,
                              stage1_floor2=None):
        # The nodes' pairs (_core.tier0_match): for large sets, first match close high-coherence
        # central-lag pairs in small chunks, then match any leftover nodes over wider chunks/lags.
        ord64 = np.ascontiguousarray(order_idx, dtype=np.int64)
        half = int(ord64.size) // 2
        if stage1_floor2 is None or ord64.size <= stage1_chunk:
            out_a = np.empty(half, dtype=np.int32)
            out_b = np.empty(half, dtype=np.int32)
            out_dl = np.empty(half, dtype=np.int64)
            count = _core.tier0_match(
                ord64, U_arr, v_arr, Sr, Si, match_lags,
                float(f2_floor), sizes, int(size_cap), int(stage2_chunk), out_a, out_b, out_dl)
            return out_a[:count], out_b[:count], out_dl[:count]

        out_a1 = np.empty(half, dtype=np.int32)
        out_b1 = np.empty(half, dtype=np.int32)
        out_dl1 = np.empty(half, dtype=np.int64)
        s1_floor2 = float(max(f2_floor, stage1_floor2))
        c1 = _core.tier0_match(
            ord64, U_arr, v_arr, Sr_s1, Si_s1, lags_s1,
            s1_floor2, sizes, int(size_cap), int(stage1_chunk), out_a1, out_b1, out_dl1)
        paired = np.zeros(U_arr.shape[0], dtype=bool)
        if c1 > 0:
            paired[out_a1[:c1]] = True
            paired[out_b1[:c1]] = True
        rem = ord64[~paired[ord64]]
        if rem.size < 2:
            return out_a1[:c1], out_b1[:c1], out_dl1[:c1]
        half2 = int(rem.size) // 2
        out_a2 = np.empty(half2, dtype=np.int32)
        out_b2 = np.empty(half2, dtype=np.int32)
        out_dl2 = np.empty(half2, dtype=np.int64)
        c2 = _core.tier0_match(
            rem, U_arr, v_arr, Sr, Si, match_lags,
            float(f2_floor), sizes, int(size_cap), int(stage2_chunk), out_a2, out_b2, out_dl2)
        if c1 == 0:
            return out_a2[:c2], out_b2[:c2], out_dl2[:c2]
        if c2 == 0:
            return out_a1[:c1], out_b1[:c1], out_dl1[:c1]
        return (
            np.concatenate((out_a1[:c1], out_a2[:c2])),
            np.concatenate((out_b1[:c1], out_b2[:c2])),
            np.concatenate((out_dl1[:c1], out_dl2[:c2])),
        )

    def _pack_cluster(bvecs_c64, offs_i32, mems_i32, alphas_arr, max_dl):
        # A level as a Tier0Cluster, its members' retentions measured as the engine meets
        # them (k <= 4 members at 0.96 at their build lag met the engine at ~0.99)
        nc_out = int(offs_i32.size) - 1
        specs_out = _band_slots(bvecs_c64, b0, k0, k_lo)
        lpad = int((max_dl + R - 1) // R) if max_dl > 0 else 0
        alphas_arr = _screener_retention(bvecs_c64, offs_i32, mems_i32, alphas_arr, lpad,
                                         W32, WC64, exp_all64, R, v, exp_ri=exp_ri)
        rat = round((nc_out / float(nt)) * 20.0) / 20.0
        raw_a = float(np.mean(alphas_arr) - 0.5 * np.std(alphas_arr))
        eff_a = max(0.5, min(1.0, math.floor(raw_a * 200.0 + 1e-9) / 200.0))
        return Tier0Cluster(specs=specs_out, offsets=offs_i32, members=mems_i32,
                            lag_pad=lpad, ratio=rat, alpha=eff_a,
                            member_alphas=np.asarray(alphas_arr, np.float32))

    # The first level (_core.tier0_pair_level): the templates' pairs, their lags refined in
    # complex128, made clusters of two where the two are coherent to rho_min, with the
    # pair's screener and its members' retentions; every other template a cluster of its own
    pa, pb, pdl = _run_chunked_matching(perm, U64, v, floor2, stage1_floor2=stage1_floor2_p1)
    level_128 = np.empty((nt, length), dtype=np.complex128)
    level_v = np.empty(nt, dtype=np.float64)
    level_dl = np.empty(nt, dtype=np.int64)
    level_offsets = np.empty(nt + 1, dtype=np.int32)
    members = np.empty(nt, dtype=np.int32)
    alphas = np.empty(nt, dtype=np.float64)
    nc, max_abs_dl = _core.tier0_pair_level(
        C, inv_sqrt_v, v, W, exp_all, int(s_step - 1), float(rho_min), int(0.85 * nt),
        pa, pb, pdl, level_128, level_v, level_dl, level_offsets, members, alphas, exp_all64)
    if nc == 0:
        return empty_ret
    # The current level: its clusters' vectors, variances, lags and CSR partition
    cur_nc = nc
    cur_vecs_128 = level_128[:nc]
    cur_v, cur_dl, cur_offsets = level_v[:nc], level_dl[:nc], level_offsets[:nc + 1]
    cur_members, cur_alphas = members, alphas

    prev_cl = _pack_cluster(cur_vecs_128.astype(np.complex64), cur_offsets, cur_members,
                            cur_alphas, max_abs_dl)
    out_levels = [prev_cl]
    if cap_arity <= 2:
        return tuple(out_levels + [None] * (num_slots - len(out_levels)))

    # Passes 2..num_slots: iterative hierarchical matching + minimax weight synthesis up to cap_arity
    alpha_floor = max(0.88, min(0.93, float(rho_min) + 0.03))
    rho_min_hi = max(0.84, float(rho_min) - 0.05)
    coarse_floor_hi = rho_min_hi * coarse_scale
    f2_hi = coarse_floor_hi * coarse_floor_hi
    stage1_floor2_hi = (min(0.96, rho_min_hi + 0.07) * coarse_scale) ** 2

    pass_lags = np.ascontiguousarray(dls)
    for p_idx in range(2, num_slots + 1):
        if cur_nc < 2 or (pass2 is not None and not pass2(prev_cl)):
            break
        pass_cap = min(cap_arity, 1 << p_idx)
        sz_cur = cur_offsets[1:] - cur_offsets[:-1]
        valid_cur = (cur_v > 0.0) & (sz_cur < pass_cap)
        valid_cur_idx = np.flatnonzero(valid_cur)
        if valid_cur_idx.size < 2:
            break

        # the clusters' unit vectors, and those that may merge by mean in-band frequency
        inv_sqrt_vc = np.empty(cur_nc, dtype=np.float64)
        Uc_64 = np.empty((cur_nc, length), dtype=np.complex64)
        permc = np.empty(cur_nc, dtype=np.int64)
        permc = permc[:_core.tier0_units(cur_vecs_128, cur_v, valid_cur.view(np.uint8), sqrt_W,
                                         k_lo, inv_sqrt_vc, Uc_64, permc)]

        ca_arr, cb_arr, cdl_arr = _run_chunked_matching(
            permc, Uc_64, cur_v, f2_hi, sizes=sz_cur, size_cap=pass_cap,
            stage1_floor2=stage1_floor2_hi,
        )
        if not ca_arr.size:
            break
        ca_arr, cb_arr = ca_arr.astype(np.int64), cb_arr.astype(np.int64)

        # The next level (_core.tier0_pass): every candidate merge's members aligned in the
        # two clusters' common frame and their screener synthesised; a merge whose members
        # all keep alpha_floor of their SNR replaces its two clusters
        next_128 = np.empty((cur_nc, length), dtype=np.complex128)
        next_v = np.empty(cur_nc, dtype=np.float64)
        next_dl = np.empty(cur_nc, dtype=np.int64)
        next_offsets = np.empty(cur_nc + 1, dtype=np.int32)
        members_hi = np.empty(nt, dtype=np.int32)
        alphas_hi = cur_alphas.copy()
        merged, max_dl_hi = _core.tier0_pass(
            C, inv_sqrt_v, v, W, exp_all64, (shifts_tr, shifts_ti), pass_lags, int(s_step - 1),
            cur_vecs_128, inv_sqrt_vc, cur_v, cur_dl, cur_offsets, cur_members, ca_arr, cb_arr,
            cdl_arr, 2 * p_idx, alpha_floor,
            next_128, next_v, next_dl, next_offsets, members_hi, alphas_hi)
        if not merged:
            break
        # The merged level becomes the current one
        cur_nc -= merged
        cur_vecs_128 = next_128[:cur_nc]
        cur_v, cur_dl, cur_offsets = next_v[:cur_nc], next_dl[:cur_nc], next_offsets[:cur_nc + 1]
        cur_members, cur_alphas = members_hi, alphas_hi
        prev_cl = _pack_cluster(cur_vecs_128.astype(np.complex64), cur_offsets, cur_members,
                                cur_alphas, max_dl_hi)
        out_levels.append(prev_cl)

    return tuple(out_levels + [None] * (num_slots - len(out_levels)))


def cluster_tier0_templates(spectra, power, n, band, k0=0, rho_min=0.90, max_arity=2):
    """Build a lag-and-phase-aligned Tier-0 coarse screener bank up to ``max_arity``.

    Parameters
    ----------
    spectra : array_like
        Complex frequency-domain template bank of shape ``(nt, k_bins)``.
    power : array_like
        Expected nonnegative filter-output power profile of length ``n``.
    n : int
        Full fine FFT block length.
    band : int
        Tier-0 coarse FFT band length ``b0`` (must divide ``n`` and be ``< n // 2``).
    k0 : int, optional
        Starting fine bin offset of Tier 0 (default ``0``).
    rho_min : float, optional
        Minimum PSD-weighted in-band coherence required to merge a Pass-1 pair (default ``0.90``).
    max_arity : int, optional
        Maximum templates merged into a single screener in ``{2, 3, 4}`` (default ``2``).

    Returns
    -------
    Tier0Cluster or None
        Precomputed screener spectra ``(nt0, b0)``, CSR ``offsets`` ``(nt0 + 1,)``,
        ``members`` ``(nt,)``, coarse window ``lag_pad``, quantized count ``ratio``,
        and conservative signal-retention factor ``alpha``, or ``None`` when ``nt < 2``
        or fewer than 15% of templates merge.
    """
    cands = cluster_tier0_candidates(
        spectra, power, n, band, k0=k0, rho_min=rho_min, max_arity=max_arity
    )
    if int(max_arity) <= 2:
        return cands[0]
    best = None
    for cl in cands:
        if cl is not None:
            best = cl
    return best


def _screener_retention(bvecs, offsets, members, alphas, lag_pad, W32, WC64, exp_all64, R, v,
                        exp_ri=None):
    """Each clustered member's retention as the engine meets it.

    The retention is the peak, over the lags the screener's padded window reaches
    (``|lag| <= lag_pad * R`` fine samples), of the screener's overlap with the member, in the
    member's variance units: ``alpha = sqrt(max_l |<b_c, C_t * exp_l>|^2 / v_t^2)``.
    Since ``WC64 = W * C_t / sqrt(v_t)``, the per-template peak squared inner product is
    ``max_mag2[t]``, giving ``sqrt(max_mag2[t] / v_t)`` directly with no ``v_c`` round-trip.

    Parameters
    ----------
    bvecs : numpy.ndarray
        ``(nc, length)`` complex64 in-band screener vectors.
    offsets, members : numpy.ndarray
        CSR partition of the templates into the ``nc`` screeners.
    alphas : array_like
        ``(nt,)`` starting retentions; singletons keep theirs.
    lag_pad : int
        Coarse lags of padding the engine searches around each screener's window.
    W32 : numpy.ndarray
        ``(length,)`` float32 inverse-PSD weights (retained for signature compatibility).
    WC64 : numpy.ndarray
        ``(nt, length)`` complex64 ``W * C_t / sqrt(v_t)``.
    exp_all64 : numpy.ndarray
        ``(2R + 1, length)`` complex64 fine-lag phase ramps for lags ``-R .. R``.
    R : int
        Fine samples per coarse sample.
    v : numpy.ndarray
        ``(nt,)`` weighted member variances.
    exp_ri : tuple of numpy.ndarray, optional
        Pre-split read-only ``(exp_all_r, exp_all_i)`` float32 arrays from ``_lag_tables``.

    Returns
    -------
    numpy.ndarray
        ``(nt,)`` float64 retentions, at most 1.
    """
    del W32
    sizes = np.diff(offsets)
    out = np.asarray(alphas, dtype=np.float64).copy()
    if not np.any(sizes > 1):
        return out
    t_m = members[np.repeat(sizes > 1, sizes)]
    reach = min(R, int(lag_pad) * R)
    max_mag2 = np.empty(out.size, dtype=np.float64)
    bvecs_c = (bvecs if (isinstance(bvecs, np.ndarray) and bvecs.dtype == np.complex64
                         and bvecs.flags.c_contiguous) else np.ascontiguousarray(bvecs, dtype=np.complex64))
    wc_c = (WC64 if (isinstance(WC64, np.ndarray) and WC64.dtype == np.complex64
                     and WC64.flags.c_contiguous) else np.ascontiguousarray(WC64, dtype=np.complex64))
    if exp_ri is not None:
        exp_arg = exp_ri
    elif (isinstance(exp_all64, np.ndarray) and exp_all64.dtype == np.complex64
          and exp_all64.flags.c_contiguous):
        exp_arg = exp_all64
    else:
        exp_arg = np.ascontiguousarray(exp_all64, dtype=np.complex64)
    off_c = (offsets if (isinstance(offsets, np.ndarray) and offsets.dtype == np.int32
                         and offsets.flags.c_contiguous) else np.ascontiguousarray(offsets, dtype=np.int32))
    mem_c = (members if (isinstance(members, np.ndarray) and members.dtype == np.int32
                         and members.flags.c_contiguous) else np.ascontiguousarray(members, dtype=np.int32))
    _core.tier0_retention(
        bvecs_c,
        wc_c,
        exp_arg,
        off_c,
        mem_c,
        int(R),
        int(reach),
        max_mag2,
    )
    out[t_m] = np.minimum(1.0, np.sqrt(max_mag2[t_m] / v[t_m]))
    return out


def reprice_tier0_cluster(donor, spectra, power, n, band, k0=0, min_alpha=0.85,
                          max_alpha_drop=0.04):
    """Re-normalize a donor ``Tier0Cluster`` and measure its retentions under a target profile.

    Performs lightweight band setup (skipping unit-vector sorting), rescales each multi-member
    screener so its variance under the target profile weights matches its members' mean
    variance, replaces singleton screeners with the target profile's exact scaled templates,
    recomputes exact member retentions via :func:`_screener_retention`, and rejects poor matches.

    Parameters
    ----------
    donor : Tier0Cluster
        Screener cluster built under a reference profile with matching ``band`` and ``k0``.
    spectra : array_like
        Complex frequency-domain template bank of shape ``(nt, k_bins)``.
    power : array_like
        Expected nonnegative filter-output power profile of length ``n``.
    n : int
        Full fine FFT block length.
    band : int
        Tier-0 coarse FFT band length.
    k0 : int, optional
        Starting fine bin offset of Tier 0 (default ``0``).
    min_alpha : float or None, optional
        Minimum allowed effective and worst-member retention (default ``0.85``; ``None``
        disables this check).
    max_alpha_drop : float or None, optional
        Maximum allowed retention drop relative to ``donor.alpha`` (default ``0.04``; ``None``
        disables this check).

    Returns
    -------
    Tier0Cluster or None
        Repriced screener cluster under the target profile, or ``None`` if incompatible or
        rejected by retention guards.
    """
    if donor is None:
        return None
    n, b0, k0 = int(n), int(band), int(k0)
    H = np.asarray(spectra)
    if H.ndim != 2 or H.shape[0] < 2 or b0 < 1 or b0 >= n // 2 or n % b0 != 0:
        return None
    nt = int(H.shape[0])
    offsets = np.asarray(donor.offsets, dtype=np.int32)
    members = np.asarray(donor.members, dtype=np.int32)
    nc = int(offsets.size) - 1
    if (offsets.ndim != 1 or nc < 1 or int(offsets[0]) != 0 or int(offsets[-1]) != nt
            or members.shape != (nt,) or np.asarray(donor.specs).shape != (nc, b0)):
        return None
    sizes = offsets[1:] - offsets[:-1]
    if np.any(sizes < 1):
        return None

    # Lightweight target-profile band setup (no U64 unit vectors or frequency sort).
    p = _norm_profile(np.asarray(power, dtype=np.float32), n)
    k_lo, k_hi = _band_slice(n, b0, k0)
    length = k_hi - k_lo
    if length <= 0 or k_hi > H.shape[1]:
        return None
    p_band = p[k_lo:k_hi]
    total = float(p_band.sum())
    if total <= 0.0:
        return None
    H_band = np.ascontiguousarray(H[:, k_lo:k_hi], dtype=np.complex128)
    C = np.empty((nt, length), dtype=np.complex128)
    W = np.empty(length, dtype=np.float64)
    v = np.empty(nt, dtype=np.float64)
    valid = np.empty(nt, dtype=np.bool_)
    inv_sqrt_v = np.empty(nt, dtype=np.float64)
    sqrt_W = np.empty(length, dtype=np.float64)
    WC64 = np.empty((nt, length), dtype=np.complex64)
    if _core.tier0_band(H_band, np.ascontiguousarray(p_band, dtype=np.float64),
                        1.0 / math.sqrt(total), C, W, v, valid.view(np.uint8), inv_sqrt_v,
                        sqrt_W, WC64) != 0:
        return None
    if int(np.count_nonzero(valid)) < 2:
        return None
    W32 = W.astype(np.float32)
    R, _, _, exp_all64, _, _, _, _, _, _, _, exp_all_r, exp_all_i = _lag_tables(n, k_lo, k_hi, b0)

    bvecs = _unwrap_band_slots(donor.specs, b0, k0, k_lo, length)
    new_bvecs = np.empty_like(bvecs)

    # Singletons take the target profile's exact scaled template directly.
    single_idx = np.flatnonzero(sizes == 1)
    if single_idx.size > 0:
        new_bvecs[single_idx] = C[members[offsets[:-1][single_idx]]].astype(np.complex64)

    # Multi-member screeners require all members to be valid and rescale to unit-noise parity.
    multi_idx = np.flatnonzero(sizes >= 2)
    if multi_idx.size > 0:
        cid = np.repeat(np.arange(nc, dtype=np.int32), sizes)
        in_multi = sizes[cid] >= 2
        if not np.all(valid[members[in_multi]]):
            return None
        bvecs_m = bvecs[multi_idx]
        v_c = np.dot(
            bvecs_m.real.astype(np.float64) ** 2 + bvecs_m.imag.astype(np.float64) ** 2,
            np.asarray(W32, dtype=np.float64),
        )
        if not np.all(np.isfinite(v_c) & (v_c > 0.0)):
            return None
        cluster_v_sum = np.add.reduceat(v[members], offsets[:-1])
        target_v = cluster_v_sum[multi_idx] / sizes[multi_idx]
        if not np.all(np.isfinite(target_v) & (target_v > 0.0)):
            return None
        new_bvecs[multi_idx] = (bvecs_m * np.sqrt(target_v / v_c)[:, None]).astype(np.complex64)

    specs_out = _band_slots(new_bvecs, b0, k0, k_lo)
    alphas = _screener_retention(
        new_bvecs, offsets, members, np.ones(nt, dtype=np.float64), int(donor.lag_pad),
        W32, WC64, exp_all64, int(R), v, exp_ri=(exp_all_r, exp_all_i),
    )
    if not np.all(np.isfinite(alphas)):
        return None
    raw_a = float(np.mean(alphas) - 0.5 * np.std(alphas))
    eff_a = max(0.5, min(1.0, math.floor(raw_a * 200.0 + 1e-9) / 200.0))
    if min_alpha is not None and (eff_a < float(min_alpha) or float(np.min(alphas)) < float(min_alpha)):
        return None
    if max_alpha_drop is not None and eff_a < float(donor.alpha) - float(max_alpha_drop):
        return None
    return Tier0Cluster(
        specs=specs_out,
        offsets=offsets,
        members=members,
        lag_pad=int(donor.lag_pad),
        ratio=float(donor.ratio),
        alpha=eff_a,
        member_alphas=np.asarray(alphas, dtype=np.float32),
    )


#: Smallest member retention a Tier-1 sub-screener may have (cluster_tier1_from_tier0).
TIER1_ALPHA_MIN = 0.995


def cluster_tier1_from_tier0(spectra, power, n, tier0_cluster, band1, k0=0, rho_min=0.985,
                             alpha_min=TIER1_ALPHA_MIN):
    """Build a Tier-1 sub-screener bank by pairing members inside each Tier-0 cluster.

    Pairs are scored at band ``band1`` with the same C kernels Tier-0 clustering uses
    (``_core.tier0_pairs_within``: each multi-member Tier-0 cluster's pairs over the coarse
    shifts, matched greedily by coherence; ``_core.tier0_refine_lags`` for the exact fine
    lag), and merged into unit-variance screeners. Each merged member's retention is then
    measured as the engine meets it (:func:`_screener_retention`), and any pair with a member
    below ``alpha_min`` is split again, so the threshold model's Tier-1 loss stays small and
    is passed to :func:`chain_thresholds` (``tier1_cluster``) exactly.

    Parameters
    ----------
    spectra : array_like
        Complex frequency-domain template bank of shape ``(nt, k_bins)``.
    power : array_like
        Expected nonnegative filter-output power profile of length ``n``.
    n : int
        Full fine FFT block length.
    tier0_cluster : Tier0Cluster
        Active Tier-0 screener bank; only its multi-member clusters are split further.
    band1 : int
        Tier-1 coarse FFT band length ``b1`` (must divide ``n`` and be ``< n // 2``).
    k0 : int, optional
        Starting fine bin offset of Tier 1 (default ``0``).
    rho_min : float, optional
        Minimum PSD-weighted in-band coherence at ``band1`` to merge a pair (default ``0.985``).
    alpha_min : float, optional
        Minimum measured member retention a merged pair must keep (default
        ``TIER1_ALPHA_MIN`` = 0.995).

    Returns
    -------
    Tier0Cluster or None
        Tier-1 sub-screener bank (``specs`` ``(nc1, b1)``, CSR ``offsets``/``members`` nested
        inside ``tier0_cluster``'s clusters, ``lag_pad``, ``alpha`` = smallest member
        retention, ``member_alphas``), or ``None`` when no pair merges.
    """
    if tier0_cluster is None:
        return None
    n, b1, k0 = int(n), int(band1), int(k0)
    setup = _band_setup(spectra, power, n, b1, k0)
    if setup is None:
        return None
    (nt, k_lo, length, C, W, v, valid, inv_sqrt_v, U64, WC64, W32, R1, s_step, exp_all, exp_all64,
     dls, dls_ord, Sr, Si, _, _, _) = setup
    exp_ri1 = _lag_tables(n, k_lo, k_lo + length, b1)[11:]
    off0 = np.asarray(tier0_cluster.offsets, dtype=np.int32)
    mem0 = np.asarray(tier0_cluster.members, dtype=np.int32)
    if off0.size < 2 or int(mem0.size) != nt or not np.any(np.diff(off0) >= 2):
        return None
    coarse_floor = float(rho_min) * (0.90 if s_step > 1 else 1.0)
    floor2 = coarse_floor * coarse_floor

    # The valid members of each Tier-0 cluster paired greedily by their coherence over the
    # coarse shifts, best first, each member at most once
    pa = np.empty(nt // 2, dtype=np.int32)
    pb = np.empty(nt // 2, dtype=np.int32)
    dl0 = np.empty(nt // 2, dtype=np.int64)
    count = _core.tier0_pairs_within(off0, mem0, valid.view(np.uint8), U64, v, Sr, Si,
                                     np.ascontiguousarray(dls_ord, dtype=np.int64), floor2,
                                     pa, pb, dl0)
    if not count:
        return None
    pa, pb, dl0 = pa[:count], pb[:count], dl0[:count]

    # Exact fine lag and coherence per pair, then keep pairs at rho_min
    Ca_u = C[pa] * inv_sqrt_v[pa, None]
    Cb_u = C[pb] * inv_sqrt_v[pb, None]
    prod_ab = np.ascontiguousarray((W[None, :] * Ca_u.conj()) * Cb_u, dtype=np.complex128)
    pdl = np.empty(pa.size, dtype=np.int64)
    g = np.empty(pa.size, dtype=np.complex128)
    _core.tier0_refine_lags(prod_ab, exp_all, dl0, int(R1),
                            int(s_step - 1) if s_step > 1 else 0, pdl, g)
    rho = np.abs(g)
    keep = rho >= float(rho_min)
    if not np.any(keep):
        return None
    pa, pb, pdl, g, rho = pa[keep], pb[keep], pdl[keep], g[keep], rho[keep]
    Ca_u, Cb_u = Ca_u[keep], Cb_u[keep]

    # Unit-variance pair screeners (cluster_tier0_candidates' Pass-1 synthesis)
    target_v = 0.5 * (v[pa] + v[pb])
    pair_vecs = ((np.sqrt(target_v / (2.0 * (1.0 + rho))))[:, None]
                 * (Ca_u + (g.conj() / rho)[:, None] * (Cb_u * exp_all[pdl + R1]))
                 ).astype(np.complex64)

    # each template's Tier-0 cluster, by its position in mem0
    cluster_of = np.repeat(np.arange(off0.size - 1), np.diff(off0))

    def _assemble(sel):
        # CSR layout in Tier-0 cluster order (so Tier-1 clusters nest): in each cluster its
        # merged pairs first, each where its smaller template stands, then its single templates
        partner = np.full(nt, -1, dtype=np.int64)
        slot = np.full(nt, -1, dtype=np.int64)
        idx = np.flatnonzero(sel)
        partner[pa[idx]] = pb[idx]
        partner[pb[idx]] = pa[idx]
        slot[pa[idx]] = idx
        head = slot[mem0] >= 0
        single = partner[mem0] < 0
        place = np.flatnonzero(head | single)
        order = place[np.argsort(2 * cluster_of[place] + single[place], kind="stable")]
        first = mem0[order]
        pair = head[order]
        bvecs = np.empty((order.size, length), dtype=np.complex64)
        bvecs[pair] = pair_vecs[slot[first[pair]]]
        bvecs[~pair] = C[first[~pair]].astype(np.complex64)
        offs_i32 = np.zeros(order.size + 1, dtype=np.int32)
        np.cumsum(1 + pair, out=offs_i32[1:])
        mems_i32 = np.empty(int(offs_i32[-1]), dtype=np.int32)
        mems_i32[offs_i32[:-1]] = first
        mems_i32[offs_i32[:-1][pair] + 1] = partner[first[pair]]
        max_dl = int(np.max(np.abs(pdl[idx]))) if idx.size else 0
        lpad = int((max_dl + R1 - 1) // R1) if max_dl > 0 else 0
        alphas = _screener_retention(bvecs, offs_i32, mems_i32, np.ones(nt), lpad,
                                     W32, WC64, exp_all64, R1, v, exp_ri=exp_ri1)
        return bvecs, offs_i32, mems_i32, lpad, alphas

    # Measure retentions; split pairs with a member below alpha_min until all remaining keep it
    sel = np.ones(pa.size, dtype=bool)
    while True:
        bvecs, offs_i32, mems_i32, lpad, alphas = _assemble(sel)
        bad = sel & ((alphas[pa] < float(alpha_min)) | (alphas[pb] < float(alpha_min)))
        if not np.any(bad):
            break
        sel &= ~bad
        if not np.any(sel):
            return None

    nc1 = int(offs_i32.size) - 1
    specs_out = _band_slots(bvecs, b1, k0, k_lo)
    a_min = float(np.min(alphas))
    return Tier0Cluster(
        specs=specs_out,
        offsets=offs_i32,
        members=mems_i32,
        lag_pad=lpad,
        ratio=round((nc1 / float(nt)) * 20.0) / 20.0,
        alpha=math.floor(a_min * 1000.0 + 1e-9) / 1000.0,
        member_alphas=np.asarray(alphas, dtype=np.float32),
    )
