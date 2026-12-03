"""A bank knows whether its output power lies at both signs of frequency, and every part that
depends on it is told: the reference's rebinning (tests/test_equivalence.py has the end to
end test), the pricing of block sizes, the joint trial's key, a search's leaf banks."""
import numpy as np
import pytest

from matchedfilter import TimeDomainFilterBank, _banktrial, _calibration
from matchedfilter.search import HierarchicalSearch, Inner, Leaf, Root

RATE = 2048.0
DELTA_F = 1.0 / 16
POWER = np.where(np.arange(16385) * DELTA_F > 20.0, np.maximum(np.arange(16385) * DELTA_F, 1.0) ** (-7.0 / 3), 0.0)


def _taps(complex_taps, ntemplates=6, count=400):
    rng = np.random.default_rng(3)
    taps = rng.standard_normal((ntemplates, count))
    if complex_taps:
        taps = taps + 1j * rng.standard_normal((ntemplates, count))
    return taps.astype(np.complex64 if complex_taps else np.float32)


def _bank(complex_taps=False, **options):
    return TimeDomainFilterBank(_taps(complex_taps), engine="hier", threshold=5.5,
                                false_dismissal=1e-3, binsize=256, **options)


def test_only_real_taps_on_a_series_not_declared_analytic_are_two_sided():
    assert _bank().two_sided_output
    assert not _bank(analytic=True).two_sided_output
    assert not _bank(complex_taps=True).two_sided_output


@pytest.mark.parametrize("analytic", [False, True])
def test_block_sizes_are_priced_on_the_profile_the_gates_get(monkeypatch, analytic):
    """The model ranks a bank's block sizes with the reference rebinned as its gates will get
    it: mirrored for a two-sided bank. (Priced one-sided, a real bank's best size and its
    modelled cost were those of a bank with twice the signal power.)"""
    monkeypatch.setenv("MF_AUTOTUNE", "0")
    asked = []
    price = _calibration.price_block_sizes

    def spy(*args, **kwargs):
        asked.append(kwargs.get("mirrored"))
        return price(*args, **kwargs)

    monkeypatch.setattr(_calibration, "price_block_sizes", spy)
    bank = _bank(analytic=analytic)
    bank.set_reference(POWER, delta_f=DELTA_F)
    assert asked and all(mirrored is (not analytic) for mirrored in asked), asked


def test_two_sided_banks_keep_a_joint_trial_of_their_own():
    """An arm's chains and costs differ between a bank whose gates see half its power and
    one whose gates see all of it, so they do not pool rounds or share a lock; a one-sided
    bank's key is what it was."""
    keys = {}
    for name, options in (("two-sided", dict()), ("analytic", dict(analytic=True)),
                          ("quadrature", dict(complex_taps=True))):
        bank = _bank(**options)
        bank.set_reference(POWER, delta_f=DELTA_F)
        keys[name] = _banktrial._trial_key(bank)
    assert keys["two-sided"].endswith("|two-sided") and keys["two-sided"].startswith("bank-cost|")
    assert "two-sided" not in keys["analytic"] and "two-sided" not in keys["quadrature"]
    assert keys["two-sided"] == keys["quadrature"] + "|two-sided", keys


def test_a_search_tells_a_real_leaf_below_a_quadrature_filter_its_series_is_analytic():
    """A quadrature inner filter's output is analytic. A leaf with real taps below it is made
    with analytic=True; one below the root, whose series is real, is not; and a caller's own
    leaf option is kept."""
    n = 1 << 13
    below_root = Leaf(_taps(False), [400] * 6, node_id="below the root")
    below_filter = Leaf(_taps(False), [400] * 6, node_id="below a quadrature filter")
    quadrature = Inner(np.array([1.0 + 0.0j], np.complex64), children=[below_filter], node_id="quadrature")
    root = Root(np.ones(n // 2 + 1, np.complex64), (80, 3600), children=[quadrature, below_root],
                node_id="root")
    options = dict(engine="hier", false_dismissal=1e-3, binsize=256)
    search = HierarchicalSearch([root], threshold=5.5, leaf_options=options)
    assert search.leaf_bank(root, below_filter, "H1").analytic
    assert not search.leaf_bank(root, below_filter, "H1").two_sided_output
    assert search.leaf_bank(root, below_root, "H1").two_sided_output
    declared = HierarchicalSearch([root], threshold=5.5, leaf_options=dict(options, analytic=False))
    assert not declared.leaf_bank(root, below_filter, "H1").analytic
