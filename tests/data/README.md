# Test data

- `fixed_costs.json`: the CPU cost models and prices every test runs on (tests/fixed_costs.py),
  measured with `tools/record_fixed_costs.py --repeats 5` (each value the median of five fresh
  processes on one idle core of a Zen 5, AVX-512), rounded to three significant figures.
