# Evaluations

Synthetic investigation benchmark.

```powershell
python -m evals
```

Writes `evals/reports/latest.json` and `evals/reports/latest.md` from an actual run. Do not hand-write those files.

Exit code 0 means every scenario passed. Exit code 1 means at least one scenario failed its acceptance criteria; the reports are still written, and the failing scenario IDs are printed to standard error.

See [docs/evaluation.md](../docs/evaluation.md) for metrics and scenarios.
