"""Backend-neutral geometry of the packed (fp16) coarse kernel, shared by the Vulkan and
Metal hosts (one launch rule, so hosts and harnesses that dispatch a coarse build
directly cannot disagree)."""
from . import _config, _costfile
import re
from . import _choice
from ._choice import _log_autotune


def coarse_launch(nd, nt, ppg, tile, cspan):
    """(binsize-slot value, workgroup count) for a packed coarse build, on every backend.

    Tiled builds (tile > 1) take ragged tiles: the slot carries the data row count and
    ceil(nd * ceil(nt/tile) / ppg) groups run. Untiled builds with more than one pair per
    group take ragged groups (tierb.slang RAGGED GROUPS): the row count again, and
    ceil(nd * nt / ppg) groups; a group's spare slots compute and write nothing, so no
    backend pads its rows. One pair per group is exact geometry, with the coarse span in
    the slot. The host and every harness that dispatches a coarse build directly must use
    this, so the two cannot disagree."""
    if tile > 1:
        return nd, -(-(nd * -(-nt // tile)) // ppg)
    if ppg > 1:
        return nd, -(-(nd * nt) // ppg)
    return cspan, nd * nt


#: Templates per pair slot a tiled build may carry. The host never assumes one: it offers
#: every tile shipped for a band and layout and the device's measured choice runs. A fixed
#: per-band table (tuned once, on RDNA) cost 11% of the fine stage on GCN and 4% on the
#: RDNA part it was tuned for, at band 256 alone.
TILE_PROBE = (2, 4, 8, 16)


def coarse_stem(band, ppg, tile):
    """File stem of a packed coarse build, as every build script and host spells it: "p1"
    and "t1" are omitted (tierb_256_c16, tierb_256_c16p4t2)."""
    return "tierb_%d_c16%s%s" % (band, "p%d" % ppg if ppg > 1 else "",
                                 "t%d" % tile if tile > 1 else "")


def layout_label(band, ppg, tile, twt, subgroup=0):
    """A coarse layout's name on every backend: the build's stem, "w" when its twiddles come
    from the fp16 table, and "@<size>" when the pipeline requires a subgroup size (Vulkan):
    tierb_256_c16p2t2w, tierb_512_c16@16. The cost file keys and MF_COARSE_LAYOUT use it."""
    return coarse_stem(band, ppg, tile) + ("w" if twt else "") + ("@%d" % subgroup if subgroup else "")


def forced_layout(band):
    """The layout MF_COARSE_LAYOUT names for this band (comma-separated layout_label names;
    each names its own band), or None. The choice then takes it without timing, on every
    backend, so tests and measurements can run each layout through the production path."""
    for name in (_config.get("MF_COARSE_LAYOUT") or "").split(","):
        name = name.strip()
        if next((t for t in name.split("_") if t.isdigit()), None) == str(band):
            return name
    return None


#: Pairs per group a packed build may carry (the builds shipped decide which exist).
PPG_PROBE = (1, 2, 4, 8, 16, 32)


def candidates(band, build, twt_options, max_invocations, max_shared, subgroup_sizes=None):
    """Every coarse layout (subgroup, ppg, tile, twt) a device may run at this band, on every
    backend: each shipped build (build(ppg, tile, twt) -> its manifest record, or None)
    whose recorded group fits the device's max_invocations and whose recorded workgroup
    memory fits its max_shared, at each twiddle source the backend gives it (twt_options(tile)),
    at each subgroup size it can require for that group (subgroup_sizes(group) -> sizes; 0:
    the device's own). Untiled first, by packing; the first is the layout a device that
    cannot be timed runs. The measured choice (shortlist) decides among them all."""
    out = []
    for tile in (1,) + TILE_PROBE:
        for ppg in PPG_PROBE:
            for twt in twt_options(tile):
                rec = build(ppg, tile, twt)
                if (rec is None or rec["local_size"][0] > max_invocations
                        or rec["lds_bytes"] > max_shared):
                    continue
                group = rec["local_size"][0]
                out.extend((sg, ppg, tile, twt) for sg in
                           (subgroup_sizes(group) if subgroup_sizes is not None else (0,)))
    return out


def parse_label(label):
    """(band, ppg, tile, twt, subgroup) of a coarse layout's name (layout_label's inverse),
    or None for a name that is not a packed fp16 build."""
    m = re.fullmatch(r"tierb_(\d+)_c16(?:p(\d+))?(?:t(\d+))?(w?)(?:@(\d+))?", label)
    if m is None:
        return None
    band, ppg, tile, twt, sg = m.groups()
    return int(band), int(ppg or 1), int(tile or 1), int(bool(twt)), int(sg or 0)


#: Interleaved rounds the fastest few of a screen are re-timed in together (screen).
RETIME_ROUNDS = 5
#: How many of a screen's fastest are re-timed together; the two fastest of those are the
#: shortlist the device trial plays on real batches.
RETIME = 3


def screen(stages, time_full, time_screen=None, rounds=3, screen_cut=4.0):
    """{candidate: time} over staged candidate sets: every backend's coarse screen, which
    ranks candidates on synthetic dispatches for a shortlist (the device trial then plays the
    two fastest on real batches: shortlist, _settings.slot).

    stages: candidate lists, or callables given the times so far that return the next list
    (the Vulkan tiles are offered at the two fastest untiled layouts only: building a
    pipeline is most of the cost). Within a stage, candidates are screened with time_screen
    (a short dispatch) and only those within screen_cut of the fastest get time_full, both
    in interleaved rounds (_choice.fastest_of_rounds): some layouts are pathological on some devices
    (band 256 at subgroup 32 on an Iris Xe), and a full dispatch of one can run long enough
    for a driver to reset the device -- they never reach a real call. The RETIME fastest
    overall are then timed again together in interleaved rounds, so a burst that covered one
    stage cannot order them. None when a timer is (no timestamps)."""
    out = {}
    for st in stages:
        cs = list(st(out) if callable(st) else st)
        if not cs:
            continue
        times = _choice.fastest_of_rounds(cs, time_screen, rounds) if time_screen else {}
        if times is None:
            return None
        # A candidate whose timer recorded nothing has no time: it is neither the fastest the
        # cut is taken from nor kept (it would rank first at 0.0).
        timed = [t for t in times.values() if not _choice.no_time(t)]
        if times and not timed:
            continue
        keep = [c for c in cs if not times
                or (not _choice.no_time(times[c]) and times[c] <= screen_cut * min(timed))]
        full = _choice.fastest_of_rounds(keep, time_full, rounds)
        if full is None:
            return None
        times.update(full)
        out.update(times)
    lead = sorted((c for c in out if not _choice.no_time(out[c])), key=out.get)[:RETIME]
    if len(lead) > 1:
        again = _choice.fastest_of_rounds(lead, time_full, RETIME_ROUNDS)
        if again is None:
            return None
        out.update(again)
    return out


def tile_offer(cands, times, scatter):
    """The tiled layouts of cands the screen times after the untiled ones (times: the untiled
    stage's): those at every untiled (subgroup, pairs per group) timed within `scatter` of the
    fastest untiled time, at the two fastest whatever the scatter, and wherever no untiled
    sibling was timed. A time of 0 (a timer that recorded nothing) leads no tiles.

    The untiled layouts lie within a few percent of each other and their tiled siblings much
    further apart (band 256 on the 8060S: untiled 1.00-1.07 of the fastest, the best tiled
    0.73, the tiles of the third-ranked untiled pair). Offered at the two fastest untiled
    alone, a reshuffle of the untiled ranking inside its scatter left the best tiled layout
    untimed; with scatter=0 this is that rule."""
    timed_ok = {c: t for c, t in times.items() if c[2] == 1 and t > 0}
    lead = set()
    if timed_ok:
        best = min(timed_ok.values())
        ranked = sorted(timed_ok, key=timed_ok.get)
        lead = {c[:2] for c in ranked[:2]} | {c[:2] for c in ranked
                                               if timed_ok[c] <= best * (1.0 + scatter)}
    timed = {c[:2] for c in times}
    return [c for c in cands if c[2] > 1 and (c[:2] in lead or c[:2] not in timed)]


def shortlist(memo, kind, device, band, cands, label, kernel_id, measure, tiebreak=None,
              forced=None):
    """(first, second or None) of cands: the screen's fastest two (measure(cands) -> {candidate:
    time}, screen), kept in MF_COST_FILE under kind|device|band|labels|k<kernel_id> so every
    process sharing the file reproduces them and a build with other kernels screens afresh
    (_costmodel.gpu_kernel_id). The first is the default, the second the alternative the
    device trial plays on real batches (_settings.slot). Ties go by tiebreak(c), then the
    candidates' order. Held in memo (the device's) for the process. forced (a label,
    forced_layout's) is taken as it is, unscreened and unstored; a label that is not a
    candidate here raises ValueError naming the candidates. A device that cannot be timed
    runs the first candidate, unstored."""
    labels = [label(c) for c in cands]
    if forced is not None:
        if forced not in labels:
            raise ValueError("%s: no candidate %r at band %d on this device; candidates: %s"
                             % (kind, forced, band, ", ".join(labels)))
        return cands[labels.index(forced)], None
    if len(cands) == 1:
        return cands[0], None
    key = "%s|%s|%d|%s|k%s" % (kind, device, band, ";".join(labels), kernel_id)
    hit = memo.get(key)
    if hit is not None:
        return hit
    by_label = dict(zip(labels, cands))
    first, second = _costfile.stored_choice(key), _costfile.stored_choice(key, "alt")
    if first in by_label:
        hit = memo[key] = (by_label[first], by_label.get(second))
        return hit
    times = measure(list(cands)) or {}
    # only the candidates offered, and only those with a time (_choice.no_time)
    times = {c: t for c, t in times.items() if c in cands and not _choice.no_time(t)}
    if not times:
        return cands[0], None
    rank = {c: i for i, c in enumerate(cands)}
    order = sorted(times, key=lambda c: (times[c], tuple(tiebreak(c)) if tiebreak else (), rank.get(c, 0)))
    hit = memo[key] = (order[0], order[1] if len(order) > 1 else None)
    _costfile.store_choice(key, label(hit[0]), **({"alt": label(hit[1])} if hit[1] is not None else {}))
    _log_autotune("%s %s band %d -> %s (then %s)  %s", kind, device, band, label(hit[0]),
                  None if hit[1] is None else label(hit[1]),
                  {label(c): "%.3g" % t for c, t in sorted(times.items(), key=lambda kv: kv[1])[:4]})
    return hit
