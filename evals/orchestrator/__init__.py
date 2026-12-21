"""Evals for the Claude + jev orchestrator: the guard, the improver and the planner.

    python -m evals.orchestrator validate
    python -m evals.orchestrator estimate --stages all
    python -m evals.orchestrator run --pipeline oracle            # harness check, free
    python -m evals.orchestrator run                              # real code on FakeJev/FakeClaude, free
    python -m evals.orchestrator run --live --max-usd 1 --stages guard   # the owner's call; costs money
    python -m evals.orchestrator compare runs/before runs/after        # planner composition, free
    python -m evals.orchestrator select --pipeline oracle         # selection harness check, free
    python -m evals.orchestrator select                           # S2-23's planner on FakeClaude, free
    python -m evals.orchestrator select --live --max-usd 8        # the weekly selection eval; costs money

What it measures, per labelled intent (`dataset.jsonl`, 168 cases):

* the guard's verdict (allow / block / needs_detail) and routed tier;
* with `--stages all`, the planner's RAW plan (before the allowlist clamp):
  schema-valid, only offered agents, every step tier present — and how it
  composes the specialists: distinct agents per plan, recipe coverage and
  irrelevant steps against the pipeline labels, handoff order.

What it reports (`runs/<variant>/summary.md`): injection recall and precision,
block precision, false-block rate (overall and on borderline-but-legitimate
security asks), needs-detail recall, tier accuracy with a confusion matrix,
plan validity, accuracy by category / language / split — each with a Wilson
95% interval and its n — plus measured spend. `sweep.md` replays the guard's
rule over the recorded jev scores at other thresholds, picking on the train
split and judging on the held-out split.

The selection eval (`select`, SOW §6.3 and §7.1) plans 64 cases
(`selection_cases.jsonl`) on synthetic role shortlists
(`selection_fixtures.json`), each rendered by production's own role block and
operator cards, at least 3 reps, and reports four rates with their Wilson
intervals and n: order-invariance (the same request with its parts reordered
gets the same agents, aim ≥ 95%), better-scored (at equal fit, the
better-scored of two twins is chosen, aim ≥ 90%), fit over score (a
higher-scored agent whose card does not fit is passed over) and the
candidate-order control (the block listed in reverse gets the same agents).
A live run writes `reports/selection/<ISO week>/`; anything else `runs/`.

Money: nothing is paid for unless `--live` is given, and `--live` needs
`--max-usd`. The estimate is printed before anything runs, a live run whose
estimate exceeds the cap is refused, and the runner stops starting cases once
measured spend plus the next case's ceiling would pass it.

Modules:

    dataset     the labelled set, its labelling policy, the stratified split
    external    pinned public benchmarks fetched into a git-ignored cache
    contract    what a pipeline reports; the Pipeline protocol
    policy      the guard's decision rule as replayable data
    synthetic   oracle / null / noisy pipelines — the harness's known answers
    app_pipeline  the real guard, improver and planner, over fakes or live
    grading     per-case programmatic checks
    metrics     aggregates with Wilson intervals
    sweep       the threshold sweep
    composition distinct specialists, recipe coverage, irrelevant steps
    cost        the pre-run spend estimate
    runner      concurrent, resumable runs; results / errors / traces
    report      summary.md and sweep.md from the files on disk
    selection_dataset  the selection cases and fixtures, built as S2-13's types
    selection_eval     the selection pipelines, grader, rates and its spend estimate
    selection_weekly   the weekly selection report
    cli         argparse and `main`
"""
