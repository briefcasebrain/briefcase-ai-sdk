# Baseline drift

Save what "normal" looked like for your LLM calls, then check a later window against it:
latency, tokens, cost, errors, refusals, finish reasons, model mix and how the outputs
themselves are distributed. It runs as a report or as a CI gate.

Flow: **Review**. Feature id: `drift-baseline`. Status: experimental.

The existing `briefcase.drift.DriftCalculator` measures consistency *inside one batch*; this
compares a window *against a saved baseline*. It is Python on the standard library, except
embedding spread and shift, which need the native extension.

## The one command

```bash
briefcase-ai drift baseline save prod --from runs.jsonl --last 500
briefcase-ai drift check prod --from today.jsonl --fail-on attention
```

`--from` takes any JSONL file of decision records (`briefcase.observe("runs.jsonl")`). Select
records with `--where KEY=GLOB` (dotted keys, e.g. `model_parameters.model_name=gpt-4o*`),
`--since` / `--until` (ISO time or an age such as `24h`, `7d`) and `--last N`.

### Real output

Captured on 2026-11-21 in a temporary `HOME` (shown as `/tmp/home`) with **synthetic records**:
400 classification-style records over five days for the baseline file, and a "today" file of 150
records generated with slower latency, an 8% error rate, a second model on a third of the calls
and a new output label. The `ok` run checks the baseline file's own later days (not part of the
saved baseline). `briefcase-ai drift ...` was invoked through the command module's `register()`
(what the CLI's command discovery does). Lines for signals that were `ok` were removed from the
first check below for length; nothing else was edited.

```text
$ briefcase-ai drift baselines
No baselines in /tmp/home/.briefcase/baselines.
Next: briefcase-ai drift baseline save prod --from runs.jsonl
[exit 0]

$ briefcase-ai drift baseline save prod --from prod-week.jsonl --until 2026-11-13T00:00:00Z
Saved baseline 'prod': 256 records, 2026-11-10T00:00:00+00:00 .. 2026-11-12T23:11:00+00:00
  file      /tmp/home/.briefcase/baselines/prod.json
  signals   categories, latency_ms, lexical, output_chars, output_tokens, prompt_tokens, total_tokens
  content   no prompts or outputs; aggregates and hashes
Next: briefcase-ai drift check prod --from FILE --since 24h
[exit 0]

$ briefcase-ai drift check prod --from today.jsonl --fail-on attention
Drift check: baseline 'prod' (256 records) vs window (150 records): ATTENTION
  ATTENTION  latency_ms.psi             p95 latency rose from 1.46 s to 3.72 s; p50 rose from 1.14 s to 2.78 s (PSI 8.253)
  ATTENTION  latency_ms.ks              p95 latency rose from 1.46 s to 3.72 s; p50 rose from 1.14 s to 2.78 s (KS D 0.993; asymptotic 5% critical value 0.140)
  ATTENTION  output_chars.ks            p95 output length stayed at 8.00; p50 fell from 8.00 to 7.00 (KS D 0.273; asymptotic 5% critical value 0.140)
  ATTENTION  error.rate                 error rate rose from 0.0% to 8.7% (two-proportion z = 4.79, p = 1.69e-06)
  ATTENTION  model_mix                  model mix JSD 0.169; new: gpt-4.1-mini (30%)
  ATTENTION  output_categories          label distribution JSD 0.156 over 3 baseline labels; 27% of window outputs are labels never seen in the baseline (chi-square 79.24, df 3, p = 4.46e-17)
  ATTENTION  output_lexical             character 3-gram JSD 0.109 between baseline and window outputs (baseline split-half noise floor 0.007)
Next: briefcase-ai replay run today.jsonl --sample 20   (re-run a sample to see what changed)
[exit 1]

$ briefcase-ai drift check prod --from today-small.jsonl --fail-on attention
Drift check: baseline 'prod' (256 records) vs window (12 records): not scored
  (14 signal(s) not scored; --all lists them with the reason)
  Nothing was scored: each signal needs at least 30 records on both sides.
Next: briefcase-ai drift check prod --from today-small.jsonl --since 7d
[exit 0]

$ briefcase-ai drift check prod --from today-small.jsonl --all
Drift check: baseline 'prod' (256 records) vs window (12 records): not scored
  not scored latency_ms.psi             not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored latency_ms.ks              not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_tokens.psi          not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_tokens.ks           not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_chars.psi           not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_chars.ks            not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored prompt_tokens.mean         not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored total_tokens.mean          not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored error.rate                 not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored refusal.rate               not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored finish_reason.stop         not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored model_mix                  not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_categories          not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  not scored output_lexical             not scored: needs at least 30 records on each side, has 256 in the baseline and 12 in the window
  Nothing was scored: each signal needs at least 30 records on both sides.
Next: briefcase-ai drift check prod --from today-small.jsonl --since 7d
[exit 0]

$ briefcase-ai drift check prod --from prod-week.jsonl --since 2026-11-13T00:00:00Z --fail-on attention
Drift check: baseline 'prod' (256 records) vs window (144 records): ok
  ok         latency_ms.psi             p95 latency rose from 1.46 s to 1.48 s; p50 rose from 1.14 s to 1.16 s (PSI 0.040)
  ok         latency_ms.ks              p95 latency rose from 1.46 s to 1.48 s; p50 rose from 1.14 s to 1.16 s (KS D 0.067; asymptotic 5% critical value 0.141)
  ok         output_tokens.psi          p95 output tokens stayed at 3.00; p50 stayed at 2.00 (PSI 0.003)
  ok         output_tokens.ks           p95 output tokens stayed at 3.00; p50 stayed at 2.00 (KS D 0.027; asymptotic 5% critical value 0.141)
  ok         output_chars.psi           p95 output length stayed at 8.00; p50 stayed at 8.00 (PSI 0.001)
  ok         output_chars.ks            p95 output length stayed at 8.00; p50 stayed at 8.00 (KS D 0.024; asymptotic 5% critical value 0.141)
  ok         prompt_tokens.mean         mean prompt tokens per call stayed at 200
  ok         total_tokens.mean          mean total tokens per call stayed at 202
  ok         error.rate                 error rate stayed at 0.0% (two-proportion z = 0.00, p = 1; few events, the normal approximation is rough)
  ok         refusal.rate               refusal rate stayed at 0.0% (two-proportion z = 0.00, p = 1; few events, the normal approximation is rough)
  ok         finish_reason.stop         share of finish_reason=stop stayed at 100.0% (two-proportion z = 0.00, p = 1; few events, the normal approximation is rough)
  ok         model_mix                  model mix JSD 0.000
  ok         output_categories          label distribution JSD 0.000 over 3 baseline labels; 0% of window outputs are labels never seen in the baseline (chi-square 0.18, df 2, p = 0.915)
  ok         output_lexical             character 3-gram JSD 0.000 between baseline and window outputs (baseline split-half noise floor 0.007)
Next: briefcase-ai drift check prod --from FILE --fail-on attention   (add to CI)
[exit 0]

$ briefcase-ai drift baselines
  prod                    256 records  2026-11-10T00:00:00+00:00 .. 2026-11-12T23:11:00+00:00  models: gpt-4o-mini
Next: briefcase-ai drift check prod --from FILE
[exit 0]
```

## What it writes, and where

| What | Where | Content? |
|---|---|---|
| Baseline profile | `~/.briefcase/baselines/<name>.json` (`$BRIEFCASE_HOME` overrides `~/.briefcase`), mode 0600 | no prompts or outputs; the `--where` patterns as typed, and with `--embed` an embedding summary |
| Last check, for `briefcase-ai status` | `~/.briefcase/drift/last_check.json` | no: state and flagged signal names |

Nothing is sent anywhere by briefcase; an `embed=` hook you supply receives the output texts and
sends them wherever it sends them. Without `embed=`, a profile holds aggregates, hashes and the
`--where` patterns you selected records with: record counts; a 101-point quantile table, mean, p50, p95 and ten-bin proportions for
latency, output tokens and output length; mean prompt/total tokens and cost per call; error,
refusal and finish-reason counts; model names and counts; for classification-like outputs, the
first 16 hex digits of the SHA-256 of each normalized label with its count; character 3-gram
counts hashed (CRC-32) into 4096 bins; and, only if you pass `embed=`, the mean embedding
vector, the total variance and spread of the embeddings, and its top principal directions (16 by default)
with the variance along each. The source file is recorded by basename and SHA-256, never by path.

Two caveats: a hash of a short label ("positive") can be guessed by hashing candidate words, so
use `--no-categories` if your labels are themselves sensitive. And the embedding centroid is the
average of your output embeddings, and the principal directions are computed from them. With few
records, or many identical outputs, the centroid can equal or lie close to individual embeddings, which some embedding models let an
attacker partly invert to text. Treat a profile saved with `embed=` like the embeddings themselves.

## Signals and formulas

Every signal reports `value`, `threshold`, `n_baseline`, `n_window` and a plain reading
("p95 latency rose from 1.46 s to 3.72 s"). States: `ok`, `attention`, `insufficient_data` (not
scored) and `unavailable` (the records do not carry the field).

| Signal | Test | Default threshold |
|---|---|---|
| `latency_ms`, `output_tokens`, `output_chars` `.psi` | Population stability index over up to ten bins at the baseline's deciles (tied deciles merge bins): `PSI = sum((a - e) ln(a / e))`, proportions below 1e-4 raised to 1e-4 | `psi` 0.25 |
| same `.ks` | Two-sample Kolmogorov-Smirnov `D` = the largest absolute gap between the two empirical CDFs, baseline CDF read from its quantile table | `ks` 0.2 **and** above the asymptotic 5% critical value `1.358 * sqrt((n+m)/(n m))` |
| `prompt_tokens`, `total_tokens`, `cost_usd` `.mean` | relative change of the mean per call | `mean_rel_change` 0.25 |
| `error.rate`, `refusal.rate`, `finish_reason.<r>` | two-proportion z test, `z = (p2 - p1) / sqrt(p (1-p) (1/n1 + 1/n2))`, two-sided p | `rate_alpha` 0.01 and at least `rate_min_abs` 0.02 change; finish reasons Bonferroni-corrected |
| `model_mix` | Jensen-Shannon divergence (base 2) of model counts; new models listed | `model_mix_jsd` 0.1, or a new model above `model_new_share` 5% |
| `output_categories` | JSD of hashed label counts, with Pearson chi-square (df = labels - 1) reported | `category_jsd` 0.1 |
| `output_lexical` | JSD of hashed character 3-gram counts | `lexical_jsd` 0.1, raised to 1.5 x the baseline's split-half noise floor |
| `output_embedding` | cosine distance between the baseline and window centroids of your `embed=` vectors; `unavailable` when either centroid is within sampling noise of zero (`(n - 1)` times the squared centroid norm over the spread, below `embedding_centroid_snr`), as with centred or signed vectors, where the angle carries no signal and `output_embedding.shift` is the signal to read | `embedding_distance` 0.05, `embedding_centroid_snr` 4 |
| `output_embedding.spread` | window total variance over the baseline's (`value`), Welch z test on each record's squared distance from its centroid | `embedding_alpha` 0.01 **and** a change beyond `embedding_spread_change` 25% |
| `output_embedding.shift` | centroid shift weighted by an approximate inverse of the baseline covariance, over its expected value with no change (`value`, about 1 with no change); scaled chi-square p-value; lists up to `embedding_top` (5) window records most aligned with the shift | `embedding_alpha` 0.01 **and** above `embedding_shift_ratio` 1.5 |

Refusals are finish reasons that mean the provider refused or filtered, as found in the installed
SDKs: `content_filter` (openai), `refusal` (anthropic), `SAFETY`, `RECITATION`, `BLOCKLIST`,
`PROHIBITED_CONTENT`, `SPII`, `IMAGE_SAFETY`, `IMAGE_PROHIBITED_CONTENT`, `MODEL_ARMOR`
(google-genai), `guardrail_intervened`, `content_filtered` (Bedrock), plus any record whose
output carries a `refusal`.

Outputs count as classification-like when the baseline has 2 to 20 distinct normalized outputs,
none longer than 40 characters. Output length, categories and the lexical signal need records
captured with content; latency, tokens, rates and model mix do not.

### Embedding signals

With the same `--embed` on `save` and `check`, three signals compare the meaning of the outputs. Each
answers a different question:

| Signal | Question it answers, and how to read `value` |
|---|---|
| `output_embedding` | Did the average output turn? Cosine distance between the mean embeddings: 0 when they point the same way. |
| `output_embedding.spread` | Did the answers narrow or widen? Window variance over the baseline's: 1 is unchanged, 0.39 means the outputs vary 39% as much. |
| `output_embedding.shift` | Did the average output move in a direction the baseline rarely varies in? The move weighted by how rarely the baseline varies in its direction, over what sampling noise alone gives: about 1 under no change. |

Cosine distance measures only the angle of the average output, whatever the baseline's spread: it
reacts to ordinary movement along directions where outputs already vary a lot, and a small slice of
outputs moving somewhere new may turn the average only a little.
Shift weights the same move low along a common direction and high along a rare one, so a few records
of a new kind can be enough to flag it. Shift compares averages: groups whose moves add up to
zero cancel out.

When shift reads `attention`, start with `details.aligned` (in `--json` output): up to `embedding_top`
window records that point furthest along the weighted shift, named by `decision_id` (else `record_id`, `id`, or
`#` and the record's position). `details.rare_share` is the part of the weighted shift outside the top
principal directions; in the new-request-type
example of the documentation site it is above 0.99.

When a result can mislead:

- Shift's p-value assumes the window's covariance is the baseline's, scaled. A change in the shape of
  the outputs can make the p-value too high or too low, and spread does not always show such a change.
  Read the records in `details.aligned` before acting on a shift.
- For a window of more than 500 records and more than 250,000 values (for example 600 records of
  512-dimensional embeddings), the variance of shift's statistic is estimated from 500 records chosen
  by their content; the averages still use every record. A few extreme records can be missed, which
  makes shift fire too easily.
- A baseline whose variance is at the level of rounding error relative to its mean (for example all
  outputs embedding to one vector) gives spread and shift no scale, and they are not scored.
- The calibration below is on synthetic data. Real embeddings may behave differently.

How it is computed. Both signals run in the native extension (`briefcase._native`; Rust,
deterministic). The TypeScript package `@briefcase-ai/runtime/drift` holds the same kernel and reads
a Python profile's `embedding.kernel` object.

- Spread: a large-sample Welch z test on each record's squared distance from its centroid, scaled
  by n / (n - 1) so that windows of different sizes compare fairly.
- Shift: the centroid move weighted by an approximate inverse of the baseline covariance: the top principal
  directions (`embedding_components`, 16 by default) by their own variance and every other direction by
  the mean remaining variance, floored at 1e-8 of the mean variance per dimension. The p-value is a
  scaled chi-square approximation whose moments come from the window's own covariance, with the
  baseline's share taken as the window's scaled by the ratio of total variances; that is exact when
  the two covariances are proportional. When the window's outputs do not vary, the baseline's own
  variance is used instead.
- Principal directions come from Lanczos with full reorthogonalization from a fixed start vector,
  restarted when it exhausts an invariant subspace, within at most max(3k, k + 20) steps. When the
  dimension exceeds that budget and the largest variances are exactly tied, it can return one
  direction of the tie and a smaller one. Each component's `residual` is the measured ||Cv - λv||.
- Means use compensated summation. Total variance within (4 x 2^-52)^2 of the centroid's squared
  length is treated as rounding noise. Weighted moments that overflow give shift `insufficient_data`.
- Calibration: on synthetic null data (power-law spectra, 32 to 384 dimensions, some with fewer
  baseline records than dimensions; 200 runs each) the mean shift value was 0.97 to 1.02, the shift
  p-value fell below 0.01 in 0 to 1% of runs, and either signal reached `attention` in at most 1%.

### How long a baseline stays valid

`briefcase-ai drift validity --from runs.jsonl --baseline-n 500 --window-n 100` profiles the first
500 records (by start time), then checks each following window of 100 against it with every signal
above (the embedding signals only with `--embed`), and reports the first window that needs
attention. `valid_records` is how many records the
baseline held up for, counting the windows in which every scored signal was `ok` (a signal that was not scored, for example
an embedding signal without `--embed`, does not stop the count): a measured rebuild interval instead
of a guess. Records are replayed in time order when every record has a timestamp, else in the
order selected (`ordered_by` is `time` or `given_order`). Windows under about 100 records make the PSI signals noisy. Python: `validity_window(records, baseline_n=500,
window_n=100, embed=embed)`.

### What the numbers do and do not claim

- PSI and the JSD thresholds are **rules of thumb**, not tests: PSI under 0.1 is usually read as
  stable and above 0.25 as a large shift. Both are biased upwards with few records per bin.
- The KS critical value, two-proportion z and chi-square p-values are the textbook asymptotic
  tests. They are approximate with small samples and with ties (KS), with fewer than 10 events,
  or 10 non-events, across both sides (z; the reading says "few events"), and with expected counts under five
  (chi-square; the reading says so). The KS statistic against a saved profile uses the baseline's
  101-point quantile table, stored to six decimal places and interpolated between entries.
- Many signals are checked at once; expect occasional false alarms at the chosen levels.
- **Small samples are refused**: below `min_n` (default 30) records on either side a signal is
  `insufficient_data` and is not scored, and the reading says how many records each side had.

## Defaults and how to change them

Thresholds are listed above (`briefcase.drift.baseline.DEFAULT_THRESHOLDS`). Change any of them
per run with `--threshold KEY=VALUE` (repeatable, e.g. `--threshold psi=0.1 --threshold
min_n=50`), or in Python with `check(profile, records, thresholds={...})`. `--fail-on` decides
the exit code: `never` (default, report only), `attention` (exit 1 when any signal crosses its
threshold) or `insufficient` (also exit 1 when nothing could be scored). `--require SIGNAL` (repeatable, globs
allowed) also exits 1 unless that signal was scored, for example `--require 'output_embedding*'`. A glob checks the signals
the report contains and, when at least one of them was scored, skips a cosine left out because a
centroid is within noise; name a signal exactly to fail when it is missing or not scored. An embedding hook is
`--embed mypkg.emb:embed` on both `save` and `check` (`embed(list_of_texts) -> list of vectors`),
imported with the current directory on the path;
Embedding thresholds must be finite numbers. To turn one embedding alert off, set
`embedding_distance`, `embedding_spread_change` or `embedding_shift_ratio` to a large value. The
number of principal directions kept is `embedding_components` (16): pass it to `build_profile`, or
as a `--threshold` to `validity`. Embedding values must be finite, and for spread and shift the largest magnitude across
a set must be 0 or between 1e-30 and 1e30 (unit-normalized embeddings always are).

Python API:

```python
from briefcase.drift.baseline import build_profile, check, save_profile, select_records

profile = build_profile(select_records("runs.jsonl", last=500), "prod")
save_profile(profile)
result = check(profile, select_records("today.jsonl"))
```

## How to turn it off or undo it

Delete `~/.briefcase/baselines/<name>.json` (and `~/.briefcase/drift/` for the status summary); with
`$BRIEFCASE_HOME` set, the same paths under it.
Nothing else is changed.

## Limits and failure modes

- A baseline is only as good as its window: save it from a period you consider normal and with
  well over `min_n` records.
- Window and baseline are compared as wholes; a shift confined to one route or prompt is diluted.
  Narrow both with `--where`.
- Output length, categories and lexical drift need captured content; without it those signals
  are `unavailable` and only operational signals are scored.
- Cost needs a `cost_usd` field, a numeric `cost`, or `cost.total_usd`, `cost.usd` or `cost.total`
  on the records; no prices are bundled.
- Lines that are not JSON objects are skipped without a warning. `--since` and `--until` both include
  their bound. A check does not reuse the selection a baseline was saved with; pass it again.
- The lexical signal measures surface wording, not meaning; a paraphrase can drift lexically while
  meaning the same thing. Use `embed=` for meaning.
- The embedding signals need the same `embed=` at save and check time, with the same model version
  and preprocessing: only the vector length is checked.
- A signal that is `unavailable` does not fail a run, even with `--fail-on insufficient`, so a CI job
  missing `--embed` or the native extension still passes. Add `--require 'output_embedding*'` to
  `drift check` to fail the job unless every embedding signal was scored.

## Troubleshooting

| Symptom | What to do |
|---|---|
| "not scored: needs at least 30 records on each side" | Use more records: a longer `--since`, a larger file, or a larger baseline; lowering `--threshold min_n=` trades away reliability. |
| Output signals are missing or not scored | Records were captured without content: output length, categories and lexical signals need it; latency, tokens and rates still work. |
| CI job never fails | Add `--fail-on attention`; the default only reports. Add `--require 'output_embedding*'` if embeddings must be checked. |
| "no baseline named ..." | `briefcase-ai drift baselines` lists saved names; save one with `drift baseline save`. |
| "no records matched the selection" | Check `--where` keys (dotted, glob values) and the `--since`/`--until` times (UTC). |
| A known-good window shows `attention` | Read the signal's reading and sample sizes; loosen that threshold with `--threshold` (raise an effect threshold such as `psi`, or lower an alpha), or re-save the baseline if "normal" has changed. |
| Embedding signals are `unavailable` and the reading mentions `embed=` or dimensions | Pass the same `--embed` to `save` and `check`; a different model gives vectors that cannot be compared. |
| Spread and shift are `unavailable`: "not loaded" | Install the `briefcase-ai` wheel for your platform where the check runs; the baseline is fine. |
| Spread and shift are `unavailable`: "build it again" or "without the native extension" | Install the `briefcase-ai` wheel for your platform, then save the baseline again with `--embed`. |
| Spread and shift are `unavailable`: "all identical" or "no output text" | There is nothing to measure: the baseline outputs embed to one vector, or the window has no output text. |
| Spread and shift are `unavailable`: "refused the window" | The reading names the problem, usually values outside 1e-30..1e30; scale both baseline and window embeddings the same way, for example to unit length. |
