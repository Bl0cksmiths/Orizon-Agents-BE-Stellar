# S2-25 E2E: two outside agents, admission → routing → settle (testnet)

The Week 2 end-to-end run behind SOW §5.1 W2, *"at least one external agent
selected on merit and routed a testnet job step"*, and the selection rows behind
§6.3, *"plan steps carrying a selection record … 100%"*.

Two reference-agent instances, each owned by an **outside** operator's wallet,
go through admission (probe → canary), are routed by the planner under
`ROUTING_MODE=admitted`, deliver, and are paid by an escrow **v2** settle.
Four runs: runs 1–3 put op A (copy) through its canary jobs, and run 4 is the
merit run, where op A is chosen on score or fit and op B (translate) comes in
as a newcomer.

Everything here is **Stellar TESTNET**. Nothing touches mainnet.

The in-process version of the same path, with nothing patched between the
rules, is `tests/test_routing_two_externals.py`. Run it first. If it is red,
the deployed backend will not do better.

---

## Who does what

| Who | Does |
|---|---|
| Owner | The end-W2 deploy and its flags, operator consent (OD-C13), the read-only database queries, every "Confirm to run?" |
| Operators A and B | Register and bind their agent from their own wallets, sign and PUT their manifests, keep their instance up for the window |
| Outside buyer | Runs 1–3 on orizons.xyz from their own wallet |
| QA | Warm-ups, the pre-run checks, run 4 through the harness, every capture, the redaction and the evidence commit |

The team never signs for an operator or an outside buyer, and never holds
their keys.

## The rules these runs keep

- **Outside buyer for runs 1–3.** Promotion from `canary` to `admitted`
  counts settled jobs whose buyer is neither the agent's owner nor any wallet
  in `app/data/team_wallets.json` (`agent_metrics.promotion_jobs`). A team
  buyer's jobs prove routing but can never promote op A. An unregistered
  team key is not allowed (OD-A3, SOW §7.1).
- **Run 4 by a registered team buyer** through the harness. It proves
  selection and routing. It is not counted toward §6.3's outside-buyer
  targets.
- **Merit is never staged.** Run 4 counts as "selected on merit" only when
  op A's step is chosen **outside the exploration slot** (`exploration` is
  false on the step's record), and the record's `reason` cites op A's **score**
  or its **fit** (the specialty in its own signed card). The team does not
  change prices, cards, intents or other agents' traffic to engineer a win. If
  op A loses fairly, the run is a **shortfall**, reported with the record that
  shows why.
- **Counts only in public evidence.** Operator wallets, operator agent ids,
  buyer wallets that are not the team's, plan JSON and settle hashes stay
  private (see [Evidence](#evidence)).
- **No agent is deleted, delisted or reset**, before, during or after the
  runs. A run that goes wrong is stopped and reported. It is never cleaned up
  by removing an agent.
- **No disputes.** Every harness run stops at `--until verify`. Disputes are
  Week 3.

## Before the window

### P1. The deploy and its flags (owner)

The end-W2 BE deploy (S2-24's To Push) must be live, with:

| Variable | Value | Why |
|---|---|---|
| `ADMISSION_ENABLED` | `true` | the probe → canary → admitted gate (S2-10/S2-11) |
| `CHAIN_INGEST_ENABLED` | `true` | promotion reads the v2 `authd` and `charged` events from `chain_events` |
| `ROUTING_MODE` | `admitted` | outside agents are offered to the planner only in this mode (S2-24) |

`PLANNER_ROUTE_EXTERNAL` is gone. Delete it if the dashboard still has it.

Check what the process actually took:

```bash
curl -s https://<testnet-be>/readiness | jq '.selection.routing_mode'   # "admitted"
```

`/readiness` is root-level, so ask the backend directly. The frontend's
proxy forwards `/api/*` only. The harness reads the same field before it
plans. With `--expect-external-chosen`, a backend in `off` stops the run
with exit 10 before decompose, and nothing is planned or signed.

### P2. The two operators (owner, with the operators)

- Both operators come from the Week 0 roster (OD-C9). Neither wallet, and
  not the outside buyer's, may be in `app/data/team_wallets.json`. Check this
  before run 1, because evidence from a team wallet does not count.
- Each instance runs Example-Agent v1.1.0 or later, which serves
  `/.well-known/stellar.toml`, with `ORIZON_STELLAR_ACCOUNTS` set to **its own
  owner**. Admission's SEP-1 check reads it.
- Each operator registers on chain and binds from their own wallet, then
  signs and `PUT`s a manifest: op A with the `copy` role, op B with
  `translate`. The card's `does` and `use_when` are the operator's own words.
  The team does not edit them.
- Consent (OD-C13): ask both operators "yes / shortened only / no" for
  publishing settle links **before run 1**. Until the owner records an
  answer, settle hashes stay private and go to the reviewer on request.

Write the two ids, owners and the buyer wallet into the private folder only:

```bash
STAMP=$(date -u +%Y-%m-%dT%H%MZ)
PRIV="$ORIZON_PRIVATE_DIR/week-2-$STAMP/s2-25-e2e"
mkdir -p "$PRIV" && chmod 700 "$PRIV"
$EDITOR "$PRIV/ids.env"        # OP_A=… OP_A_OWNER=G… OP_B=… OP_B_OWNER=G…
```

Every command below sources `ids.env`. No id is typed into a shell history
that is shared, a commit or a chat.

### P3. Admission (QA reads, operators trigger)

```bash
. "$PRIV/ids.env"
for a in "$OP_A" "$OP_B"; do
  curl -s "https://<testnet-be>/api/agents/$a/admission" > "$PRIV/admission-before-$a.json"
  curl -s "https://<testnet-be>/api/agents/$a/manifest"  > "$PRIV/manifest-$a.json"
done
```

Each operator runs the probe from the operator panel (`POST
/api/agents/{id}/admission/probe`, signed by their wallet). Both must read
`canary` before run 1. Save `admission-after-probe-$a.json` the same way.

### P4. Warm both instances

Render's free tier sleeps and can miss the 100 s step deadline (F-006). A
minute before **each** run:

```bash
curl -s -o /dev/null -w '%{http_code} %{time_total}s\n' https://<op-a-instance>/
curl -s -o /dev/null -w '%{http_code} %{time_total}s\n' https://<op-b-instance>/
```

Both must answer 200. A cold start over 30 s means warm again and wait.

---

## Runs 1–3: op A's canary jobs (outside buyer)

The outside buyer, on orizons.xyz with their own wallet, asks for a **copy**
deliverable, for example three short Instagram captions for their own
business. The same intent shape is used all three times. It is never reworded
to push the planner toward op A.

Before the buyer approves, the plan card must show op A on the copy step. If
the planner chose the built-in instead, nothing is signed. Keep that plan's
selection record (below) as evidence of a fair loss, and retry **once** with
the **same** intent. A second loss is reported as is.

After each run, QA captures by GET. No key is needed:

```bash
. "$PRIV/ids.env"; N=1   # 2, 3
D="$PRIV/run-$N"; mkdir -p "$D"
curl -s "https://<testnet-be>/api/plans/<plan_id>/selection" > "$D/selection.json"
curl -s "https://<testnet-be>/api/agents/$OP_A/admission"   > "$D/admission-$OP_A.json"
python scripts/verify_external_settlement.py --agent "$OP_A" --owner "$OP_A_OWNER" \
  --tx <settle hash> --api-base https://<testnet-be> --network testnet > "$D/payout-$OP_A.txt"
```

Each run passes when:

- `selection.json` has one step per plan step, and the copy step's chosen
  candidate is op A with `executor: "external"`;
- the task delivered; and
- `verify_external_settlement.py` prints PASS.

In runs 1–3, op A may come in through the exploration slot
(`exploration: true`). That is the newcomer rule working, and it is **not**
merit. After run 3, `admission-$OP_A.json` should read `admitted`: three
settled outside jobs and no upheld dispute (S2-11, counting v2 settles per
R-11). If it does not, stop. Run 4 cannot prove merit for an agent still in
canary.

## Before run 4: the shortlist check (QA, GET only)

Read how the deployed backend itself scores the copy role. Its own records
carry the real admission state and the declared roles. These are the inputs
the planner will see:

```bash
. "$PRIV/ids.env"
curl -s "https://<testnet-be>/api/agents/$OP_A/admission" > "$PRIV/admission-before-run-4-$OP_A.json"
curl -s "https://<testnet-be>/api/agents/$OP_A/selection" > "$PRIV/selection-summary-before-run-4-$OP_A.json"
jq '.steps[] | select(.selection.role == "copy") | .selection.candidates
    | map({agent_id, admission, score, lower_bound, rank, exploration, chosen})' \
  "$PRIV/run-3/selection.json" > "$PRIV/copy-shortlist-at-run-3.json"
```

- The admission record must read `admitted`.
- The copy candidates from run 3's record show op A's score and lower bound
  next to the built-in's, as the backend scored them for run 3. Run 3's own
  job has been counted since then, so op A now reads slightly higher. The
  agent summary's `not_chosen_reasons` (`outscored`, `fit`, `exploration`)
  shows how op A has lost so far.
- If op A is level with or ahead of the built-in, or has a fit edge for the
  run-4 intent (its card's specialty), go ahead.
- If op A is clearly outscored by a built-in with a longer record and has no
  fit edge, stop. Report the merit bullet as a **shortfall**, with these files
  as the reason. A few jobs cannot outrank a long record by design (SOW
  §7.1). That is the lower bound working, not a fault to work around.

`scripts/selection_report.py` does not fit this check. It evaluates offline,
without admission rows or stored manifests. Under `ROUTING_MODE=admitted`
(which needs `ADMISSION_ENABLED`), it therefore lists every outside agent as
`not_admitted`, and under `off` as `routing_off`.

## Run 4: the merit run (registered team buyer, harness)

The intent targets op A's own signed specialty, and adds a translation step
for op B:

```bash
. "$PRIV/ids.env"
python -m scripts.lifecycle --api https://<testnet-be> --agent "$OP_A" --agent "$OP_B" \
  --intent "<a copy request in op A's card specialty, then translate it>" \
  --buyer-secret-env BUYER_E2E_SECRET --evidence-dir "$PRIV/run-4" --until verify \
  --expect-selection --expect-external-chosen 2 --dry-run
```

Read the dry run's blockers, then run it again without `--dry-run`.
`BUYER_E2E_SECRET` is the **registered** team buyer's testnet key, loaded
into the environment by the person running the command. It is never written
to a file in the repo or the evidence.

`--expect-selection` checks, before anything is signed, that every step
carries a record with a role and a reason, that exactly one candidate is
chosen and matches the step's agent, and that `GET
/api/plans/{plan_id}/selection` holds the same number of steps.
`--expect-external-chosen 2` requires two steps chosen from outside agents.

| Exit | Meaning | Next |
|---|---|---|
| 0 | settled and verified | capture, below |
| 4 | the plan left out op A or op B; nothing signed | keep `run-4/` as the fair-loss record; one retry with the same intent |
| 10 | a selection record does not hold, or `ROUTING_MODE` is not `admitted`; nothing signed | read the summary line; check P1; never retry by rewording |
| 5–8 | a stage failed after signing, or verify disagrees | stop; the evidence file holds every hash; escalate to the owner |

Then:

```bash
curl -s "https://<testnet-be>/api/plans/<plan_id>/selection" > "$PRIV/run-4/selection.json"
for pair in "$OP_A $OP_A_OWNER" "$OP_B $OP_B_OWNER"; do set -- $pair
  python scripts/verify_external_settlement.py --agent "$1" --owner "$2" --tx <settle hash> \
    --api-base https://<testnet-be> --network testnet > "$PRIV/run-4/payout-$1.txt"
done
```

**Merit holds** when, in `run-4/selection.json`, op A's step has
`exploration: false`, its chosen candidate is op A with `executor:
"external"`, and its `reason` cites op A's score or its card's specialty. op B
may be in the exploration slot. Either way it proves a second outside agent
was routed and paid. Otherwise run 4 proves routing and the merit bullet is a
shortfall.

---

## Production coverage: a daily query (owner, read-only)

§6.3's "plan steps carrying a selection record" is measured on the deployed
backend by comparing the steps of every served plan with the rows in
`selection_records`. The two tables keep data for different lengths of time:

- `stored_plans` keeps a plan for **one day** (`task_store.PLAN_RETENTION_SECONDS`)
  and is then pruned;
- `selection_records` keeps rows for 90 days.

So the coverage count can only be taken **daily**. A weekly query would find
most of the week's plans already pruned and would measure only the last day.
The owner runs it once a day. Each run starts where the last one ended, so
no plan is counted twice, and a run that comes late shows the gap instead of
hiding it. Each day's output is kept in the private folder.

```bash
COV="$ORIZON_PRIVATE_DIR/selection-coverage"; mkdir -p "$COV" && chmod 700 "$COV"
UNTIL=$(date -u +%s)
SINCE=$(cat "$COV/last-until" 2>/dev/null || echo $((UNTIL - 86400)))
if [ $((UNTIL - SINCE)) -gt 86400 ]; then
  # Plans older than a day are already pruned: count what is left, and record the gap.
  echo "$SINCE $((UNTIL - 86400))" >> "$COV/gaps"
  SINCE=$((UNTIL - 86400))
fi
OUT="$COV/$(date -u +%F)-$UNTIL.txt"
echo "window $SINCE $UNTIL" > "$OUT"
PGOPTIONS='-c default_transaction_read_only=on' psql "$DATABASE_URL" -X -A -t -F ' ' -v ON_ERROR_STOP=1 \
  -v since="$SINCE" -v until="$UNTIL" -f - >> "$OUT" <<'SQL' && echo "$UNTIL" > "$COV/last-until"
WITH plans AS (
  SELECT plan_id, jsonb_array_length((body::jsonb) -> 'plan' -> 'steps') AS steps
    FROM stored_plans
   WHERE created_at >= :since AND created_at < :until
),
recorded AS (
  SELECT r.chosen, r.candidates FROM selection_records r JOIN plans USING (plan_id)
)
SELECT
  (SELECT coalesce(sum(steps), 0) FROM plans)                                   AS steps,
  (SELECT count(*) FROM recorded)                                               AS rows,
  (SELECT count(*) FROM recorded r
    WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(r.candidates) c
                   WHERE (c ->> 'chosen')::boolean AND c ->> 'executor' = 'external')) AS external_steps,
  (SELECT count(*) FROM recorded
    WHERE chosen <> ALL (ARRAY['agt_09l5','agt_05x7','agt_01h8','agt_02k2','agt_11c0','agt_03d9',
                               'agt_12r0','agt_08j2','agt_04m1','agt_06q4','agt_07w3','agt_10b6'])) AS external_steps_by_id;
SQL
```

- `steps` is every step of every plan served in the window. `rows` is how many
  of them have a selection record. Coverage is `rows / steps`.
- `external_steps` reads the stored `executor`. `external_steps_by_id`
  counts the same thing by excluding the 12 built-in ids (`roles.BUILT_IN_ROLE`).
  If the two differ, a stored record is wrong: report it, and do not pick
  whichever looks better.
- `last-until` moves only when the query succeeds, so a failed run is
  simply repeated. Each line in `gaps` is a stretch whose plans were pruned
  before they were counted. The weekly report states every gap, and a gap
  is never estimated.

Once a week, the distinct outside agents chosen comes from
`selection_records` alone, because it does not need the plans:

```sql
SELECT count(DISTINCT r.chosen)
  FROM selection_records r, jsonb_array_elements(r.candidates) c
 WHERE r.at >= :since AND r.at < :until
   AND (c ->> 'chosen')::boolean AND c ->> 'executor' = 'external';
```

Fold the week into the report's `--production` input. It holds counts and
nothing else:

```json
{"steps": <Σ daily steps>, "rows": <Σ daily rows>, "external_steps": <Σ daily external_steps>, "external_agents": <weekly distinct>}
```

```bash
python -m evals.orchestrator select --pipeline app --live --max-usd 8 --reps 3 \
  --production "$ORIZON_PRIVATE_DIR/selection-coverage/2027-W02.json"
```

That run is its own To Push with the owner's OK, because it calls the model.
It writes `evals/orchestrator/reports/selection/2027-W02/` (REPORT.md,
metrics.json, rows.jsonl, errors.jsonl). Its agents are synthetic twins or
built-ins, and its production section is the counts above.

---

## Evidence

| What | Raw (private) | Committed (public, counts only) |
|---|---|---|
| Admission before, after the probe, after run 3 | `$PRIV/admission-*.json` | number of agents per state at each point |
| Manifests | `$PRIV/manifest-*.json` | number of manifests accepted, their roles |
| Plan and selection per run | `$PRIV/run-N/selection.json`, harness `run-4/` | per run: steps, steps with a record, steps chosen from outside agents, whether the op A step was in exploration, the reason's basis (score, fit or exploration) |
| Settle and payout | `$PRIV/run-N/payout-*.txt` | PASS count per run. Hashes and links only if OD-C13 allows |
| Shortlist before run 4 | `$PRIV/copy-shortlist-at-run-3.json`, `$PRIV/*-before-run-4-*.json` | op A's admission state, rank and score bucket in the copy role, no ids |
| Daily coverage | `$ORIZON_PRIVATE_DIR/selection-coverage/` | the folded week in the report |

The committed copy goes to the FE repo, in a **separate FE PR**:
`Sprint-2-Evidence/week-2/<stamp>/s2-25/`.

- **Counts only.** No operator agent id, operator wallet, outside buyer
  wallet, plan JSON or (without consent) settle hash. Built-in ids and team
  wallets from the register may appear.
- **`SHA256SUMS`** over the folder's files, written when it is captured:
  `(cd <folder> && sha256sum -- * > SHA256SUMS)`.
- **The id-leak gate, extended.** Before the commit, scan the folder for
  `G[A-Z2-7]{55}` that is not a team wallet, **and** for every literal in
  `ids.env` (the two agent ids and both owners). Any hit fails the commit.

  ```bash
  . "$PRIV/ids.env"
  grep -rEo 'G[A-Z2-7]{55}' <folder> | sort -u   # every hit must be in lib/team-wallets.json
  grep -rFl -e "$OP_A" -e "$OP_B" -e "$OP_A_OWNER" -e "$OP_B_OWNER" <folder> && echo LEAK
  ```

The plan-card "why this agent" screenshot from run 4 (shared with S2-24) goes
in `Sprint-2-Evidence/week-2/<stamp>/` only after the same redaction check.
Crop or blur the agent name and the owner if they are on screen.

## After a testnet reset

A testnet reset wipes the escrow, the registry contract and every account.
The backend's agent rows stay listed (never delete them, as the rules above
say), but they point at a ledger that no longer has them. To run again:

1. The team redeploys the contracts and refunds its wallets through the
   usual Week 0 funding steps. That is outside this runbook.
2. Each operator re-registers and re-binds from their wallet, then re-PUTs
   their manifest. Admission starts over at the probe. Earlier jobs do not
   carry over, because promotion counts `chain_events` on the new ledger.
3. Runs 1–4 are repeated in a new `$PRIV` stamp. Earlier evidence stays as
   it was captured. It is history of the old ledger, and its `SHA256SUMS`
   still hold.
4. `reports/selection/<week>/` is never rewritten. A week whose production
   counts span a reset says so in its "Changes since last week" section.

## Undo

If the runs expose a routing fault, the owner sets `ROUTING_MODE=off` and
restarts (S2-24), then checks `/readiness.selection.routing_mode` reads `off`.
Outside agents leave the planner's list at the next plan. Runs already
settled stand on chain. Nothing in this runbook writes to the registry, so
there is nothing else to undo.
