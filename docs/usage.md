# Using matchedfilter

This guide covers inputs, full correlations, output bins, filter banks, device
selection and hierarchical calibration. The examples execute during the documentation build. Run them
locally with `python -m matchedfilter.tutorial`.

The methods behind the library are described in
[arXiv:2611.17229](https://arxiv.org/abs/2611.17229).

## Install

```bash
pip install matchedfilter
```

The current release is alpha. Pin its version for reproducible work.
Wheels target CPython 3.11–3.15 on Linux x86-64 (glibc and musl) and macOS arm64. Source
installation requires NumPy and a C compiler.

## Inputs and normalization

`set_data()` and `set_templates()` accept frequency-domain arrays in natural
order, with shapes `(ndata, n)` and `(ntemplates, n)`. Use `complex64` spectra
from an unnormalized forward FFT, such as `numpy.fft.fft`. The filter computes
the unnormalized inverse transform of `data * conj(template)`.

Declare the dimensions when constructing the filter. Plans reuse storage;
first-use GPU dispatches and adaptive CPU layouts can still allocate.

[[example:A complete example]]

For unit-norm template spectra and independent noise with unit variance in
each real and imaginary component, the output magnitude has the normalization
used in these SNR examples. Other input normalizations change the scale of
`threshold`. Check the normalization of your data and template bank.

[[example:What comes back]]

## Output bins and thresholds

`run()` returns an array with shape `(ndata, ntemplates, nbins)`:

| Field | Type | Meaning |
|---|---|---|
| `index` | int64 | lag of the strongest sample in the bin; −1 if dismissed |
| `value` | complex64 | complex correlation at that lag; zero if dismissed |

`binsize` is the number of lags in each output bin. A full window with
`binsize=n` returns one peak per pair. A partial final bin is included.

[[example:One peak per window]]

`threshold` applies to the peak magnitude. Dismissed bins keep their place
in the output, so `peaks[d, t, j]` always refers to bin `j`.

## Keeping every lag

`CorrelationFilter` accepts the same spectra and bank dimensions as
`MatchedFilter`. Its `run()` returns a `complex64` array shaped
`(ndata, ntemplates, n)` in natural lag order. It computes the unnormalised
inverse of `data * conj(template)`, with no threshold or peak search:

```python
import numpy as np
import matchedfilter as mf

n = 1024
template = np.zeros(n, np.float32)
template[0] = 1
data = np.roll(template, 37)
full = mf.CorrelationFilter(n)
full.set_data(np.fft.fft(data).astype(np.complex64)[None, :])
full.set_templates(np.fft.fft(template).astype(np.complex64)[None, :])
values = full.run()                  # shape (1, 1, 1024)
print(np.argmax(np.abs(values[0, 0])))  # 37
```

For larger banks, `run(data=(start, count), templates=(start, count))`
selects a rectangular subrange.

For overlap-save output, construct the filter with `valid=(lo, hi)`, the
half-open lag interval valid in each FFT block. `run_series(series)` then uses
starts `0, hi-lo, 2*(hi-lo), ...`, zero-pads the final input block, and returns
one continuous `complex64` array shaped `(selected_templates, len(series))`.
The first `lo` samples start at zero; subsequent calls overwrite every valid
sample and leave that invalid prefix untouched. The filter owns and reuses the
result, so copy it if it must outlive the next call. CPU and GPU write valid
lags into this result during correlation, without assembling a block-output
cube. The GPU result uses host-cached shared storage for direct GPU writes and
practical NumPy access.

Use `run_blocks(series, starts, templates=None, out=None)` for explicit block
layouts. It gathers and zero-pads the named blocks and returns
all lags as `(blocks, selected_templates, n)`. For that form, a writable,
C-contiguous `complex64` `out` can reuse caller storage. Both forms consume
the data slots, so a later `run()` needs another `set_data()` call.
The older `run_series(series, starts, ...)` spelling remains supported.

Full results can be large. A single 2^22 correlation is 32 MiB; a 128×512
bank at that length is 2 TiB. Without `out`, the class raises before allocating
more than 512 MiB. Select a bank subrange or provide storage to process larger
results in batches.

[[example:Thresholding]]

`window=(start, end)` restricts the searched lags to `[start, end)`. Use it to
exclude the invalid wrap-around region when processing overlapping blocks.

[[example:Bounding the lags searched]]

## Output buffer lifetime

Results can reuse internal storage. Call `.copy()` to retain them after the
next filtering call. `raw=True` returns separate index and value arrays.

[[example:The output buffer is reused]]

## Filtering a time series

Flat and hierarchical peak filters use the same automatic layout:
`MatchedFilter(n, valid=(lo, hi))` or `HierarchicalFilter(n, valid=(lo, hi))`,
then `run_series(series, ...)`. Each block searches only its valid lag window;
the final window clips at the end of the series. The result remains block-major
peaks, with unused bins in the clipped final block dismissed (`index=-1`).
Peak-only output has no continuous sample series to assemble.
Automatic peak indices are absolute positions in the supplied series;
explicit-block calls retain their block-local lag indices.

Use `run_blocks(series, starts, win_start, win_end, ...)` for irregular block
layouts and per-block windows. `starts` gives each block's
input position; `win_start` and `win_end` give its lag window. Both forms gather
and pad blocks, compute forward FFTs, and filter on the selected device.
The older `run_series(series, starts, win_start, win_end, ...)` spelling remains
supported with the same block-local indices.

Templates must be set first. A later `run()` requires another `set_data()`
call because series execution reuses the data slots. GPU execution is
synchronous.

## Filter banks of FIR templates

`TimeDomainFilterBank` filters a long series with a bank of time-domain FIR
templates. It takes the taps of each template (a list of 1-D arrays, or a 2-D
array with `tap_counts=`), groups the templates by length, chooses a transform
size per group and runs overlap-save filtering. A template's centre tap,
`tap_counts[t] // 2`, is lag 0. Results are in the series' own sample
coordinates.

`engine=` selects what the bank does:

| Engine | Result |
|---|---|
| `"hier"` (default) | peaks above `threshold`, with pairs screened by the hierarchical gates |
| `"flat"` | peaks above `threshold`, every pair searched |
| `"corr"` | every lag, through `correlate_series` |

`filter_series(series)` returns a `FilterResults` with one entry per peak:
`template_indices`, `sample_indices`, `snr` (complex), `block_starts` and
`block_lengths`. `threshold=` on a call overrides the bank's;
`template_index=k` filters one template without the gates, which is how a
search follows up a candidate. A hierarchical bank needs a reference before it
filters: `set_reference(profile, delta_f=...)` takes the expected output-power
spectrum on a fine frequency grid and calibrates the gates for the bank's
`threshold` and `false_dismissal`.

[[example:A bank of FIR templates]]

Real and complex taps both work on real and complex series with the engines
`flat`, `dif` and `corr`; complex taps that are quadrature filters (the
analytic version of a real filter) turn a real series into the complex SNR.
The hierarchical engine's gates place their bands in the lower half of each
block's spectrum (bins 0 to n/2 - 1, the positive frequencies). A real filter
has about half its power there, and a quadrature filter or a filter of an
analytic series all of it; the gates are calibrated for whichever the bank is.
A bank with real taps takes its series to have power at both signs of frequency
(a real series) unless it is made with `analytic=True`: declare an analytic
series, or the gates expect half the power they get and pass nearly every pair. A signal with most of its power in the upper half,
as complex taps at negative frequencies give, is gated on the little of its
power that is left: the gates pass most pairs, so the bank stays within its
false-dismissal budget (when the reference describes every template) but runs
slowly. For such a band `engine="flat"` is the better engine, or the series and
the taps can be multiplied by the same complex exponential to move the band
into the positive frequencies.

Arguments outside what the bank can run raise `ValueError` when
the bank is built: a `false_dismissal` outside (0, 1), an unknown engine,
sample rates that are not positive, and tap counts outside their templates.

`filter_series_many(jobs)` runs several `(bank, series, kwargs)` calls as one
batch, and `correlate_and_filter_many(corr_jobs, leaf_jobs)` runs a middle
correlation and the leaf banks that read its output together (one table on the CPU;
with `tile_bytes`, interleaved in time tiles of that size). Each returns what the calls made one at a time return.

A bank can hold several noise profiles over one set of templates:
`set_reference(profile, delta_f=..., profile=name)` adds a calibration under a
name, and `filter_series(..., profile=name)` filters with it.

## Analysis windows on a filter bank

`TimeDomainFilterBank.filter_series` and `correlate_series` take `windows=`,
in series sample coordinates. It accepts `None` (the whole series), a
`slice`, a sequence of slices or `(start, stop)` pairs, or a `(K, 2)` integer
array. Python slice rules apply: `None`, negative indices and clipping to the
series. A bare pair such as `[a, b]` is rejected as ambiguous; write
`slice(a, b)` or `[(a, b)]`.

Overlapping or touching windows merge, so the result depends only on the
union of samples. One call returns exactly the results of one call per merged
window, in some order, and a block that intersects no window is never computed.
Use several windows in one call, for example one per injection in a segment,
to skip the gaps between them.

`filter_series` keeps each peak search inside its window, even when two
windows share a block. `correlate_series` returns the correlation inside the
union and exact zeros everywhere else; a supplied `out=` array is fully
overwritten.

Windows select output samples only. If a later stage needs filter context
around them, widen the windows before passing them. This is distinct from
`valid=(lo, hi)` on the plans above, which is a lag window inside each block.

## Block sizes on a filter bank

`TimeDomainFilterBank` partitions its templates by length and picks a transform
size per group. Pass `fft_lengths=` to pin the sizes; otherwise the bank decides:

* `engine='corr'` returns every lag, so its layout is a pure cost choice: the
  length-sorted templates are split into contiguous groups, and each group's
  transform size chosen, to minimise the calibrated cost per output sample
  (per-block forward cost plus per-template cost, measured once per process).
* A hierarchical bank given `binsize=` (samples per reported peak) chooses at its
  first fine-grid reference (`set_reference(profile, delta_f=...)`). It starts at
  its smallest candidate block size, and its joint trial times that against the
  next single size and against the layout the gate model and calibrated tier
  costs price cheapest, on the bank's own calls (see "Measured choices and
  reproducibility" below). With `MF_AUTOTUNE=0` it builds the priced layout.
  `max_block_length` (default 8192) bounds the candidates and is available
  before the choice, for callers that pad their series by the longest block.
  Without `binsize` the bank uses the valid-fraction rule (the smallest size with
  at least half its samples valid), keeping one peak per block by default.
* Other engines use the valid-fraction rule.

`filter_series` uses the bank's `binsize` unless the call passes its own.
With a bin size, bins start at each analysis window's first sample and are
`binsize` long, wherever the blocks fall; the last bin of a window can be
shorter. A bin that a block edge cuts is searched in two parts and reported
once. The bins therefore do not depend on the block sizes. Without a bin size
there is one peak per block, and the peaks then depend on where the blocks
fall. A hierarchical bank's gates can still dismiss different pairs at
different block sizes, so pin `fft_lengths=` when comparing trigger sets across
runs.

## Hierarchical filtering

`HierarchicalFilter` screens pairs using a coarse frequency band and refines
candidates with the full filter. Transform refinement searches every lag in
each requested bin. CPU plans supplied with real FIR taps can instead choose
direct refinement, which evaluates the full correlation only near the coarse
maximum. Each reported value is the full correlation at that lag, but a local
search can select a smaller peak or miss a stronger excursion elsewhere in the
bin. Set `MF_DIRECT_REFINE=0` to use transform refinement and recover exact bin
maxima for pairs that pass the gates. `TimeDomainFilterBank` supplies real taps
automatically when the tap and data sample rates match.

The output has the same format as `run()`; screening can omit detections.
`snr` and `fd` specify the signal strength and requested false-dismissal budget
used for calibration. See [CPU direct refinement](https://github.com/ahnitz/matchedfilter/blob/main/docs/cpu-direct-refine.md) for its
selection rules and limits.

`set_reference(power)` supplies the expected output-power spectrum, one value
per frequency bin. Include the effect of the data's noise spectrum; a template's
power alone is generally insufficient for colored noise.

[[example:The hierarchical mode]]

Automatic configuration computes the gate thresholds from the reference with the
gate model, and measures the tier costs that rank the chains on this machine; no
calibration file is needed. It raises an error when the model cannot resolve the
budget (an `fd` too small for the model's draws) or the reference has no localised
correlation peak. Alternatively, pin a chain when constructing the filter
(`chain=(b1, ...)`) and call `set_coarse_threshold(value)`, one value per tier,
before execution. Both explicit parameters are required; no model or default
threshold substitutes for them. An explicit threshold carries no modelled
false-dismissal guarantee.

[[example:When it refuses]]

Validate the supplied calibration against your template population. A coarse
pass is most useful when it dismisses many pairs; dense survivors can make it
slower than flat filtering.

## Hierarchical searches and memory

A `search.HierarchicalSearch` builds each leaf bank at its first use. By default it
keeps every one for its whole life, so a later `run` (a low-latency caller's next
blocks of data) starts filtering at once. The banks are most of what a search holds:
on a real bank, one root with about a hundred middles held about 14 GiB. See
[Low-latency searches](#low-latency-searches) for keeping a very large bank in memory.

Where they do not all fit, give the search a budget in bytes:

```python
search = HierarchicalSearch([root], threshold=6.0, leaf_options=dict(binsize=2048),
                            memory_budget=2 << 30)
```

Each root's direct children then run in consecutive blocks: a block's leaf banks are
built, the block runs over every chunk of the input, and its banks are released before
the next block's are built. A block is made of units (a child, or the two middles of a
packed pair), built one at a time and measured. Units of the two kinds -- a leaf
directly below the root, a row of middles -- grow differently, so the first unit of each
kind is a block alone, which calibrates how much that kind grows from its build to a
block's end; after that a unit joins a block only if the block's measured bytes and the
unit's prediction (its kind's mean bytes a template so far), each grown by its kind's
factor, fit the budget with the middles' correlation bank and rows. The budget covers what a block holds at its end: its leaf banks, the inner
batches below its middles, the root batch's rows for its middles and the root batch's
correlation bank (every middle's spectra: 38 MB for a top of 100 middles of up to 3337
taps). A block exceeds it only by what its last unit exceeded its prediction (times its
kind's growth factor), by growth beyond those factors, by the correlation bank's growth at its first
correlations (once, in the first block that correlates middles) and by the row slots'
alignment (bytes) -- never because of earlier units; a unit alone above the budget runs
alone (a budget below the smallest unit runs one at a time). Identical units make
identical blocks. The budget bounds what a block holds at its end, not the process's peak:
building a unit makes temporaries it does not keep, 15% to 45% of what it then holds on the
shapes measured. Outside it are the caller's own
data and what the run keeps so that nothing is computed twice: the root's output for every
chunk, and the block spectra of it that the middles' correlations read (two to four times
the root output's size for each block-size group of the middles). Nor does it cover the search's read-only copies of the roots'
profiles (a fine-grid reference per root and profile, about 4 MB each in production). The
peaks are those without a budget, up to rounding, when every call runs the same arm of its
key's joint leaf trial (`MF_AUTOTUNE=0`, or the key's trial already settled), for a
`windows` and hooks whose answers do not depend on the order in which hooks have run.
While a trial is open, the budgeted run may run another arm -- an equally valid
configuration -- on some chunks, as any two runs with an open trial may. `on_peaks` is called block by
block, each block over every chunk, and `on_series` and `on_chunk` once per chunk (see
`HierarchicalSearch.run` for the order). A hook reads the root's series and those of the
middles of its leaf's block (`PeaksContext.series` raises `ValueError` for another
block's middle), and `windows` is asked about a chunk once, when the first block reaches
it. A `windows` whose answers depend on what hooks did gives other results under a budget,
and the search cannot tell: about chunk k it has seen only the first block's `on_peaks`
for earlier chunks, and no `on_chunk` at all (`on_chunk` runs after a chunk's last block,
when every chunk has been asked about).

A budget pays where the leaf banks are most of the memory, and costs memory where they
are not, since what the run keeps grows with the number of chunks. Measured on one CPU
core, two detectors, production settings:

| bank, one root | no budget | budget | wall time |
|---|---|---|---|
| 24 middles over 109,542 complex fine filters, 8 x 1024 s | 5.6 GiB | 2.0 GiB at 1 GiB, 1.8 GiB at the floor | equal within 3% |
| the same, 24 x 1024 s | 5.9 GiB | 2.8 GiB at 1 GiB, 2.4 GiB at the floor | equal within 3% |
| 24 middles over 3992 fine filters, 50 x 512 s | 1.4 GiB | 1.9 GiB at 256 MiB, 1.8 GiB at the floor | equal within 3% |

A leaf's taps may be a loader, so a caller need not hold every leaf's taps either:
`Leaf(lambda: read_rows(group), counts, complex_taps=True)`. The search calls it when it
builds the leaf's bank and keeps nothing it returns beyond what the bank holds. A budget
is for CPU searches; a GPU search refuses one.

## Low-latency searches

A search that filters new data as it arrives builds its banks once and runs them for as
long as its process lives. Give one `HierarchicalSearch` every root the process searches
and call `run` for each update:

```python
search = HierarchicalSearch(
    roots, threshold=6.0,
    leaf_options=dict(binsize=2048, fft_lengths=(1024,), coarse_band_hz=(128, 256, 512),
                      hold="screeners"),
    inner_options=dict(fft_lengths=(16384,)))
search.run(first_inputs)       # {channel: BlockInput}: builds and calibrates every bank
search.release_setup()         # frees what only that needed
while True:
    search.run(next_inputs(), on_peaks=report)
```

- **Fixed settings.** One `fft_lengths` size leaves no timed trial to run: the cost model
  settles the rest when a bank is built. `coarse_band_hz` pins the gate bands as well; the
  thresholds still come from each root's profile, for the false-dismissal budget. Try a few
  on the machine that will run the search, or let a bank choose (no `fft_lengths`) and read
  what it chose from `bank.chosen_layout`. Two gate bands hold about 1 KB a template less than three.
  `inner_options` does the same for the middle filters, whose spectra are held on their
  blocks: the shortest size that suits their taps.
- **`hold`** says what a bank keeps of its templates. `"screeners"` keeps their taps and what
  the gates screen with, and makes a full-resolution spectrum from the taps when a survivor
  needs one. Peaks well above the threshold are the same up to rounding; a bin near it may
  report another sample, since the later gates then screen each template by itself.
- **One search, many roots.** Roots run one after another and share the memory their series
  are computed in, so it does not grow with their number.
- **Per-root arrays are the caller's.** A profile on a 0.5 Hz grid calibrates blocks of up to
  4096 samples as one at the input's resolution does, in kilobytes for megabytes. A root's
  `spectrum` may be a loader, read once a run. A leaf's `taps` may be one too, and is not
  called again once its bank is built.
- **Input blocks.** `BlockInput.valid` is the span of the block the search may look at. The
  root's transform is of the whole input block whatever that span, so with short updates it
  is most of the work. Divide the block's spectrum by the noise spectrum once and pass that,
  rather than `psds`, which has every root divide it again.
- **Where the new data is.** A leaf's peaks are searched in its `windows`, in samples of the
  leaf's own output. Filters fitted with time shifts move a signal: one arriving at sample
  t comes out of a leaf at t plus the shifts of the filters above it (and of its own
  template, `Leaf.lags`). So give `run` a `windows` function that returns the new samples
  moved by each leaf's shift, and a `valid` wide enough to hold them all. Searching one
  window for every leaf misses signals near its ends.

Measured on one Zen 5 core: 12 roots of an Einstein Telescope bank (1024 s blocks, 49,372
templates of 297 complex taps on average, in leaves of 86; 1024-sample blocks, bands
128/256/512 Hz). A leaf bank held 17,200 bytes a template with `hold="spectra"` and 4,650
with `"screeners"`, which ran the same number of instructions at every update length from
1 s to 464 s.

## Devices and supported sizes

```python
import matchedfilter as mf

print(mf.devices())
filt = mf.MatchedFilter(4096, ndata=16, ntemplates=64, device="gpu")
```

The default is CPU unless `MF_DEVICE` is set. `device="cpu"`, `"gpu"`,
`"gpu:1"`, `"cuda"` and `"auto"` are supported. `"cuda"` and `"cuda:<n>"` are
aliases of `"gpu"` and `"gpu:<n>"`: they pick a GPU of any backend, not only a
CUDA one. NVIDIA GPUs run through the CUDA driver where it is installed; other
GPUs on Linux and Windows use Vulkan, and macOS uses Metal. GPU execution
requires a compatible driver.

GPU execution is experimental. The CPU path is the one developed and measured
for release; the GPU path passes the same tests but lags it. A
`HierarchicalSearch` plans each bank on the host, which in a measured search
job left one GPU no faster than one CPU core, and a search with several noise
profiles keeps a separate leaf bank per profile on a GPU.

| Capability | CPU | GPU |
|---|---|---|
| Peak-only transform sizes | powers of two, 64–1,048,576 | powers of two, 64–65,536; device limits apply |
| Full-output transform sizes | powers of two, 1,024–4,194,304 | powers of two, 1,024–4,194,304; device limits apply |
| Flat / hierarchical filtering | yes | yes |
| `run_series()` | yes | yes |
| Input spectra / output values | complex64 | complex64 |
| Flat and refinement arithmetic | float32 | float32 |
| Coarse screening | float32 | may use reduced precision |
| Output bins | arbitrary count | split internally above 2048 bins |
| Execution | one CPU thread | selected device |

GPU workgroup and shared-memory limits can reject individual sizes. Larger
bin counts may repeat GPU transforms because output is processed in chunks.
Unsupported requests raise an error; they do not switch devices.

CPU and GPU results can differ slightly because arithmetic ordering and coarse
screening differ. Near-equal maxima can select different lags. Transform support
is independent of hierarchical calibration coverage.

## Shared arrays and input ownership

`filter.empty_shared(shape)` allocates NumPy arrays backed by GPU-accessible
storage for GPU filters. Suitable contiguous `complex64` banks can bind without
an extra input copy. Call the setter again after changing a shared bank so
cached coarse templates are refreshed.

For a full-correlation result that NumPy will read or scale, allocate
`out = filter.empty_shared((ndata, ntemplates, n), readback=True)` and pass it
to `CorrelationFilter.run(out=out)`. On Vulkan, the default shared allocation
favors GPU writes and can be slow for CPU reads. `readback=True` favors cached
CPU access; ordinary NumPy `out` is another choice when a separate copy is
acceptable. Metal uses shared storage for both settings. Automatic continuous
`run_series(series)` already owns a readback-friendly result.

Host DLPack arrays are supported. Arbitrary CUDA or ROCm device allocations
are not imported through this interface. Finish producer writes before
filtering; cross-library GPU stream synchronization is not provided. Returned
peaks use ordinary NumPy storage.

## Measured choices and reproducibility

Some choices are made by timing on the machine at hand, on the search's own calls:

- a filter bank's block size and its plans' CPU narrow screen;
- where a batch's follow-ups run (the GPU, or a CPU core);
- the coarse kernel layout and gate way at each band, and how sparse results are read;
- where a lone single-template call runs.

Each is decided by one rule. Every candidate runs the same call, back to back, in rounds
whose order reverses. The default stands unless another candidate is faster beyond the
measurement noise in three quarters of the rounds, and again in a confirmation. The gate
chain is the cost model's (its merit depends on the profile, so a trial on the first calls
misjudges it).

| Variable | Default | Effect |
|---|---|---|
| `MF_COST_FILE` | unset | A JSON file that keeps measured costs and every locked choice. A machine then measures each once, and later processes reuse it, so repeated runs make the same choices. The joint trial (block size and the Q15 screen together) runs either way, on the search's first real calls; with a file its lock is kept and later processes skip it. |
| `MF_AUTOTUNE` | `1` | `0` skips timed trials and keeps the cost model's choices (deterministic given a populated `MF_COST_FILE`). |
| `MF_AUTOTUNE_LOG` | `0` | `1` prints each trial's samples and decisions to stderr. |
| `MF_GPU_TIMING` | `0` | `1` records device time per kernel (for profiling; it adds overhead). |

Other `MF_*` variables force a single candidate for measurement (for example
`MF_CHAIN_FORCE`, `MF_COARSE_LAYOUT`, `MF_BAND_FORWARD`). They are not
needed in normal use, and forcing one bypasses the choice it would otherwise
measure. [Environment variables](environment.md) lists every one.

## Platform checks

Linux x86-64, Linux arm64 and macOS arm64 are exercised in CI. That coverage
does not establish performance or compatibility on every physical GPU.
Metal was also tested on an Apple M2 (see
[Testing Metal on physical Apple hardware](macos-test-machine.md)). macOS
x86-64 is not currently tested.

`matchedfilter.targets()` lists the available CPU targets,
`matchedfilter.backend()` reports the selected target, and `set_target()` or
`MF_ISA` selects a specific target for testing. On x86 the targets are Highway's
(AVX3_DL, AVX3, AVX2, SSE4) plus `AVX`: the SSE4 back end with its float kernels at 8 lanes,
chosen automatically on CPUs with AVX but not AVX2 (Sandy and Ivy Bridge).
`MF_ISA=SSE4` keeps the 4-lane kernels there.
