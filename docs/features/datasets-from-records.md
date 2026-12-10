# Evaluation datasets from captured records

Verb: **Review** · Status: experimental · Commands: `briefcase-ai dataset`, `briefcase-ai eval run`

## What it is for

Turn the decision records your app already captures into a versioned test set, so a
change to a prompt, model or function is checked against real production inputs. Score
any Python function against that set offline, and fail CI when the pass rate drops.

## The one command

```bash
briefcase-ai dataset from-records runs.jsonl --name triage --where decision_type=triage,status=ok
```

`runs.jsonl` is what `briefcase.observe("runs.jsonl")` writes. Then:

```bash
briefcase-ai eval run --dataset triage --target myapp.triage:classify --fail-under 0.9
```

Output below is real, captured in a temporary `HOME` with the compiled native extension
built from this checkout (`maturin develop`), so `briefcase.sanitize` ran for real. The demo
app has two prompt versions, `triage_v1` (the one "in production") and `triage_v2`; it
captured 8 `triage` records with `capture_content="full"` (one repeated, one containing an
e-mail address and a phone number) and 3 `lookup` records with `capture_content="hash"`.
The scratch directory is shown as `/tmp/demo`.

```text
$ briefcase-ai dataset from-records runs.jsonl --name lookups --where decision_type=lookup
No dataset created: none of the 11 records in runs.jsonl became a case.
  8 of 11 records skipped: did not match --where
  3 of 11 records skipped: captured without content — re-capture with content: briefcase.auto("<provider or framework>", capture_content="full") or BRIEFCASE_CAPTURE_CONTENT=full, `briefcase-ai exec --capture-content full -- <command>`, or @briefcase.capture(capture_content="full")
[exit 1]

$ briefcase-ai dataset from-records runs.jsonl --name triage --where decision_type=triage,status=ok --dedupe
Created triage@v1: 7 cases, hash ebc456c41a1b
  source     runs.jsonl  sha256 27205a1945c2  (11 records)
  filters    decision_type=triage, status=ok
  reference  recorded output
  sanitized  yes (briefcase.sanitize, native extension)
  3 of 11 records skipped: did not match --where
  1 of 11 records skipped: duplicate inputs (--dedupe)
Next: briefcase-ai eval run --dataset triage@v1 --target module:function
[exit 0]

$ briefcase-ai dataset show triage --cases 7
triage@v1  hash ebc456c41a1b  7 cases  created 2026-11-22T04:47:05+00:00
  versions   v1 (latest v1)
  source     runs.jsonl  sha256 27205a1945c2  (11 records)
  filters    decision_type=triage, status=ok
  reference  recorded
  sanitized  yes
  sdk        briefcase-ai 4.4.0, dataset schema 1
  id               input                                            reference
  c-26b681b7db7c   {"args": ["The app crashes on login"]}           'bug'
  c-9dcd36c55d4d   {"args": ["How do I export my data?"]}           'question'
  c-bc5e1f41767c   {"args": ["I was charged twice this month"]}     'bug'
  c-3062b45e6c38   {"args": ["Error 500 when saving"]}              'bug'
  c-d71faf6872ed   {"args": ["Can I get a refund for March?"]}      'bug'
  c-01f7a6f00f75   {"args": ["Invoice for [REDACTED_EMAIL] is wron… 'bug'
  c-0ab06d110b4c   {"args": ["How do I change my password?"]}       'question'
Next: briefcase-ai eval run --dataset triage@v1 --target module:function
[exit 0]
```

The sanitizer ran on every string in the case input and expected output, so the e-mail
address and phone number in the seventh ticket are already `[REDACTED_EMAIL]` and
`[REDACTED_PHONE]` in the version file, in `show` and in `export`; the case id and content
hash are computed from the sanitized text. What it does and does not catch is listed under
"What the sanitizer redacts".

Correcting expected outputs by hand (here: three tickets that production labelled `bug`
are really `billing`) is export, edit, import:

```text
$ briefcase-ai dataset export triage --format jsonl --out triage.jsonl
writing triage.jsonl (7 cases from triage@v1)
Next: edit triage.jsonl, then: briefcase-ai dataset import triage.jsonl --name triage
[exit 0]

$ briefcase-ai dataset import triage.jsonl --name triage
Created triage@v2: 7 cases, hash 41b577a112a6 (imported from triage.jsonl)
  sanitized  yes (briefcase.sanitize, native extension)
Next: briefcase-ai dataset diff triage@v1 triage@v2
[exit 0]

$ briefcase-ai dataset diff triage@v1 triage@v2
triage@v1 (ebc456c41a1b) -> triage@v2 (41b577a112a6)
  +0 added  -0 removed  ~3 changed  4 unchanged
  reference: 'recorded' -> 'provided'
  source: 'records from runs.jsonl' -> 'import of triage.jsonl'
~ c-bc5e1f41767c   reference: 'bug' -> 'billing'
~ c-d71faf6872ed   reference: 'bug' -> 'billing'
~ c-01f7a6f00f75   reference: 'bug' -> 'billing'
[exit 0]
```

Compare the two prompts. With several targets, say what is gated: the old prompt is expected
to score lower, so `--fail-under` alone exits 2 and prints the command to use. Here the new
prompt must reach 90% and must not score below the old one:

```text
$ briefcase-ai eval run --dataset triage --target triage_app:triage_v1 --target triage_app:triage_v2
eval triage@v2 (41b577a112a6): 7 cases, scorer exact
  target                prompt               cases  passed  pass rate  mean score  errors  gate  result
  triage_app:triage_v1  triage@1aa8e1bfefb4  7      4       57.1%      0.57        0       -     -
  triage_app:triage_v2  triage@f64e29b2acce  7      7       100.0%     1.00        0       -     -
Worst failures (triage_app:triage_v1):
  c-01f7a6f00f75   score 0.00  expected 'billing'  got 'bug'
  c-bc5e1f41767c   score 0.00  expected 'billing'  got 'bug'
  c-d71faf6872ed   score 0.00  expected 'billing'  got 'bug'
records: 14 eval.case + 2 eval.run -> /tmp/demo/home/.briefcase/evals/records.jsonl
Next: add --no-regression triage_app:triage_v1 (or --fail-under 0.9 --gate triage_app:triage_v2) to gate CI
[exit 0]

$ briefcase-ai eval run --dataset triage --target triage_app:triage_v1 --target triage_app:triage_v2 --fail-under 0.9
error: --fail-under with 2 targets does not say which must reach it (an old prompt is expected to score lower than a new one). Name the gated target(s):
  briefcase-ai eval run --dataset triage --target triage_app:triage_v1 --target triage_app:triage_v2 --fail-under 0.9 --gate triage_app:triage_v2
or compare against a baseline:
  briefcase-ai eval run --dataset triage --target triage_app:triage_v1 --target triage_app:triage_v2 --no-regression triage_app:triage_v1
(both flags can be combined; repeat --gate for more targets)
[exit 2]

$ briefcase-ai eval run --dataset triage --target triage_app:triage_v1 --target triage_app:triage_v2 --fail-under 0.9 --gate triage_app:triage_v2 --no-regression triage_app:triage_v1
eval triage@v2 (41b577a112a6): 7 cases, scorer exact
  target                prompt               cases  passed  pass rate  mean score  errors  gate                            result
  triage_app:triage_v1  triage@1aa8e1bfefb4  7      4       57.1%      0.57        0       -                               -
  triage_app:triage_v2  triage@f64e29b2acce  7      7       100.0%     1.00        0       >= 90.0% + >= 57.1% (baseline)  PASS
Worst failures (triage_app:triage_v1):
  c-01f7a6f00f75   score 0.00  expected 'billing'  got 'bug'
  c-bc5e1f41767c   score 0.00  expected 'billing'  got 'bug'
  c-d71faf6872ed   score 0.00  expected 'billing'  got 'bug'
records: 14 eval.case + 2 eval.run -> /tmp/demo/home/.briefcase/evals/records.jsonl
PASS  triage_app:triage_v2: pass rate 100.0% >= 90.0% (--fail-under 0.9)
PASS  triage_app:triage_v2: pass rate 100.0% >= 57.1% (baseline triage_app:triage_v1 57.1%, tolerance 0)
Next: briefcase-ai dataset show triage@v2
[exit 0]

$ briefcase-ai eval run --dataset triage --target triage_app:triage_v2 --target triage_app:triage_v1 --no-regression triage_app:triage_v2
eval triage@v2 (41b577a112a6): 7 cases, scorer exact
  target                prompt               cases  passed  pass rate  mean score  errors  gate                  result
  triage_app:triage_v2  triage@f64e29b2acce  7      7       100.0%     1.00        0       -                     -
  triage_app:triage_v1  triage@1aa8e1bfefb4  7      4       57.1%      0.57        0       >= 100.0% (baseline)  FAIL
Worst failures (triage_app:triage_v1):
  c-01f7a6f00f75   score 0.00  expected 'billing'  got 'bug'
  c-bc5e1f41767c   score 0.00  expected 'billing'  got 'bug'
  c-d71faf6872ed   score 0.00  expected 'billing'  got 'bug'
records: 14 eval.case + 2 eval.run -> /tmp/demo/home/.briefcase/evals/records.jsonl
FAIL  triage_app:triage_v1: pass rate 57.1% < 100.0% (baseline triage_app:triage_v2 100.0%, tolerance 0)
Next: briefcase-ai dataset show triage@v2 --cases 20  (inspect the failing inputs)
[exit 1]
```

A single target keeps the short form (`--fail-under` gates it):

```text
$ briefcase-ai eval run --dataset triage --target triage_app:triage_v2 --fail-under 0.9
eval triage@v2 (41b577a112a6): 7 cases, scorer exact
  target                prompt               cases  passed  pass rate  mean score  errors  gate      result
  triage_app:triage_v2  triage@f64e29b2acce  7      7       100.0%     1.00        0       >= 90.0%  PASS
records: 7 eval.case + 1 eval.run -> /tmp/demo/home/.briefcase/evals/records.jsonl
PASS  triage_app:triage_v2: pass rate 100.0% >= 90.0% (--fail-under 0.9)
Next: briefcase-ai dataset show triage@v2
[exit 0]
```

### Score probabilities and compare targets

For a model that returns a probability (a number in [0, 1], or a dict with `probability`) and
0/1 references, `--metric auc|brier|logloss` adds the metric per target. `--compare BASELINE`
gates every other target on the gain over BASELINE: a paired bootstrap resamples the cases,
scores both targets on each draw, and the low end of the interval must reach `--min-gain`
(default 0). `--cluster-by KEY` resamples whole groups that share case metadata `KEY`, so
correlated cases (members of one household, rows of one account) do not narrow the interval.
Pass rate cannot make this call: below, a retrain that only adds noise keeps the same pass
rate and passes `--no-regression`, while `--compare` fails it.

```text
$ briefcase-ai eval run --dataset churn --scorer churn_app:at_half --target churn_app:v1 --target churn_app:v1_retrained --target churn_app:v2 --metric auc --metric brier --compare churn_app:v1 --cluster-by household --show 0
eval churn@v1 (4e7c56bf14a3): 400 cases, scorer churn_app:at_half
  target                  prompt  cases  passed  pass rate  mean score  errors  gate           result
  churn_app:v1            -       400    253     63.2%      0.63        0       -              -
  churn_app:v1_retrained  -       400    253     63.2%      0.63        0       auc gain >= 0  FAIL
  churn_app:v2            -       400    281     70.2%      0.70        0       auc gain >= 0  PASS
Metrics (cases with a probability):
  churn_app:v1            auc 0.6769  brier 0.2664  (400 cases)
  churn_app:v1_retrained  auc 0.6773  brier 0.2639  (400 cases)
  churn_app:v2            auc 0.8442  brier 0.2159  (400 cases)
records: 1200 eval.case + 3 eval.run -> /tmp/demo/home/evals/records.jsonl
FAIL  churn_app:v1_retrained: auc gain +0.0004 [95% CI -0.0077, +0.0082] < 0 vs churn_app:v1 (1000 cluster resamples of 200 household, seed 0)
PASS  churn_app:v2: auc gain +0.1673 [95% CI +0.1379, +0.1982] >= 0 vs churn_app:v1 (1000 cluster resamples of 200 household, seed 0)
Next: briefcase-ai dataset show churn@v1 --cases 20  (inspect the failing inputs)
[exit 1]
```

The first `--metric` is the one compared. Gain is higher AUC, or lower Brier or log loss. The
interval is a percentile bootstrap (`--ci 0.95`, `--resamples 1000`, `--seed 0`); the same seed
gives the same interval. A metric needs both classes: a draw with one class is skipped and
`resamples_used` in `--json` says how many counted. The design needs at least 2 resampling units
(cases, or clusters with `--cluster-by`), and for AUC the classes must not each sit in a single unit. A target that
raised on a case has no prediction for it: its metrics skip that case, and `--compare` exits 2,
since both targets must be scored on every case. Problems the dataset shows (references that are
not 0/1, a `--cluster-by` value missing or null, a degenerate design) exit 2 before any target runs;
problems in the outputs exit 2 after the run, before any record is exported.

The gate measures gain; it does not detect leakage. A target that reads the label passes it.

### Check whether blanks predict the reference

A field can carry the outcome through whether it is blank rather than through its value. History
fields taken from a snapshot made after the outcome window can be blank for exactly the records
whose state did or did not change. Say the snapshot holds a product block only for accounts that had
the product when it was taken: every account that opened one after the cutoff has a block, so a
blank history field means "did not open". Every such field looks historic, so a rule on field names
or timestamps does not see it, and a median fill plus a missing indicator turns it into a feature.

`dataset missingness` compares each input field's blank rate (`None`, NaN, a blank
string, an absent key; `missingness_report` in Python also treats pandas `NA` and `NaT` as blank) between cases with reference 1 and cases with reference 0. Here `accounts` is
600 synthetic cases whose `hist_*` block is blank for most accounts that did not open a product
after the cutoff:

```console
$ briefcase-ai dataset missingness accounts@v1
accounts@v1: 600 cases, 194 with reference 1, 5 fields, threshold 0.05, alpha 0.01
  FLAG hist_balance                     blank   0.0% of 1,  89.7% of 0  AUC 0.052  p 2e-116  blank means label 0
  FLAG hist_count                       blank   0.0% of 1,  89.7% of 0  AUC 0.052  p 2e-116  blank means label 0
  ok   region                           blank  14.9% of 1,   9.1% of 0  AUC 0.529  p 0.037  blank means label 1
  FLAG blank together: hist_balance, hist_count  blank 364  AUC 0.052
  2 field(s) never or always blank, not scored
flagged: hist_balance, hist_count
```

`AUC` is the AUC of the blank indicator, `0.5 + (rate of 1 - rate of 0) / 2`. A field is flagged
when it is more than `--threshold` (default 0.05) from 0.5 and the two-sided Fisher exact p-value
of its blank-by-reference table is below `--alpha` (default 0.01) divided by the number of fields
scored. The first rule ignores gaps too small to matter on large data; the second ignores gaps that
few cases or many fields produce by chance. `region` above differs by less than the threshold.
Scored fields whose blanks fall on the same cases are listed together: they usually come from one
source block. Exit 0 clean, 1 flagged, 2 usage (references not 0/1, inputs that are not objects of
fields). The same check runs in Python on records or columns, a DataFrame included:

```python
from briefcase.datasets.missingness import missingness_report

report = missingness_report(rows, labels)        # rows: list of dicts, or {column: values}
report["flagged"]                                # sorted field names
```

A flag says the blank pattern separates the classes; it does not say why. Confirm the cause in the
data's documentation before changing anything, then run the check again on the data the model will
train on.

The check is a screen, not a proof. Passing says only that no field met both rules: a difference
smaller than the threshold, or one too uncertain at the corrected level, can remain. It reads blanks,
so it cannot see:

- a feature derived before masking that turns the blank pattern into a number, such as a count of
  observed months, a zero-quarter count or a smoothed ratio;
- a blank filled, scaled or recoded before the check: a median fill, a standardized count where 0
  became -1.19, or a text encoding such as `"band_0"`.

So order the work: select the source fields, mask or drop the leaking blocks, run the check, and
only then derive features. A field the check never saw is not covered by it.

### What the sanitizer redacts

`briefcase.sanitize.Sanitizer` was run on a ticket and on a captured output (both inside
`@capture(capture_content="full")` records, then `dataset from-records` without
`--allow-unsanitized`). Checked against the real extension:

| Content | Result |
|---|---|
| E-mail (`jane.doe@example.com`, `jane.doe+tag@sub.example.co.uk`, upper case) | redacted: `[REDACTED_EMAIL]` |
| US phone (`+1 415-555-0132`, `(415) 555-0132`) | redacted: `[REDACTED_PHONE]` |
| International phone (`+44 20 7946 0958`, `+49 30 901820`), bare digits (`4155550132`) | **not redacted** |
| IBAN (`DE89370400440532013000`, spaced `DE89 3704 0044 …`, `GB82WEST12345698765432`) | redacted: `[REDACTED_IBAN]` |
| AWS access key id (`AKIAIOSFODNN7EXAMPLE`), AWS secret key assignment, GitHub / Slack tokens | redacted: `[REDACTED_API_KEY]` |
| JWT with a full-length signature | redacted: `[REDACTED_API_KEY]` |
| A short, truncated JWT (`eyJ….eyJ….abc`) | **not redacted** |
| SSN, credit card number, IPv4 address | redacted |
| `password=…`, `Authorization: Bearer abc.def.ghi`, PEM private keys | **not redacted** |
| Names, street addresses, dates of birth, passport numbers, free text | **not redacted** |
| Dictionary keys | redacted since this change (values always were) |
| Numbers that are not strings (an `int` phone number) | not touched |

Treat the sanitizer as a safety net for the common patterns, not as anonymization: read the
`dataset show` / `export` output of a new dataset before sharing it, and use
`--redact-fields name,address` for fields you know are personal.

Without the native extension the command refuses (captured on a build that lacked it):

```text
$ briefcase-ai dataset from-records runs.jsonl --name triage
error: the native sanitizer (briefcase.sanitize) is not available, so PII in inputs/outputs would be copied as-is. Install a wheel with the native core (pip install --force-reinstall briefcase-ai) or re-run with --allow-unsanitized
[exit 2]
```

## What it writes or sends, and where

| What | Where | Content? |
|---|---|---|
| Dataset versions | `~/.briefcase/datasets/<name>/v<N>.jsonl` (`$BRIEFCASE_HOME` overrides `~/.briefcase`), mode 0400 | Yes: case inputs and expected outputs, sanitized when the native extension is present |
| Eval records (`eval.case` per case, `eval.run` per target) | `--to`, else `$BRIEFCASE_EXPORTER` / `OTEL_EXPORTER_OTLP_ENDPOINT`, else `~/.briefcase/evals/records.jsonl` | No: SHA-256 digests of input, output and reference, unless `--capture-content` |
| Eval history (for `briefcase-ai status`) | `~/.briefcase/evals/history.jsonl` | No: counts, pass rates, target names |
| Exports | stdout, or the `--out` path you give | Yes |

Nothing is sent over the network unless you point `--to` or `BRIEFCASE_EXPORTER` at a URL.

A version file is the editable format: a header line, then one case per line.

```json
{"briefcase_dataset": {"name": "triage", "version": "v1", "hash": "7ab9…", "source": {"file": "runs.jsonl", "sha256": "b077…", "records": 11}, "filters": ["decision_type=triage", "status=ok"], "sample": null, "reference": "recorded", "sanitized": false, "schema_version": "1", "sdk_version": "4.4.0", "created_at": "…"}}
{"id": "c-26b681b7db7c", "input": {"args": ["The app crashes on login"]}, "reference": "bug", "metadata": {"decision_id": "…", "prompt_name": "triage", "prompt_version": "1aa8e1bfefb4"}, "content_sha256": "…"}
```

Only `input` is required when you write cases by hand; `id` defaults to a hash of the
input and `content_sha256` is always recomputed.

## Defaults and how to change them

| Default | Change it with |
|---|---|
| Every record except `eval.case` / `eval.run` | `--where KEY=GLOB` (repeat or comma-separate; `KEY!=GLOB` negates). Keys: any record field or dotted path, plus `status` (`ok`/`error`/`cancelled`), `model`, `prompt_name`, `prompt_version` |
| All matching records | `--sample N --seed S` (seed defaults to 0, so the draw is repeatable) |
| Duplicates kept (ids get `-2`, `-3`) | `--dedupe` keeps the first case per input |
| Recorded output is the expected output | `--reference none`: no expected output; label later via export/edit/import |
| Sanitize with `briefcase.sanitize` | Required when the native extension is missing: `--allow-unsanitized` |
| No field redaction | `--redact-fields email,phone` replaces those keys anywhere with `[REDACTED]` |
| Scorer `exact` (strings compared after trimming whitespace) | `--scorer contains`, `json` (parse and compare), or `module:function(output, reference, case)` returning a bool, a number (passes at >= 1.0) or `{"score": …, "passed": …}` |
| One case at a time | `--concurrency N` (threads; results and order are identical) |
| Exit 0 whatever the pass rate | One target: `--fail-under 0.9` exits 1 below the rate. Several targets: `--fail-under 0.9 --gate NEW` (repeat `--gate`) gates only the named targets; `--no-regression OLD [--tolerance 0.02]` exits 1 when any other target scores below `OLD` by more than the tolerance. Several targets with `--fail-under` and no `--gate` exit 2. Exit codes: 0 pass, 1 gate failed, 2 usage |
| No metric gate | `--metric auc --compare OLD [--min-gain 0] [--cluster-by KEY]` exits 1 unless each other target's paired-bootstrap gain interval over `OLD` starts at or above the minimum. `--ci 0.95`, `--resamples 1000`, `--seed 0`. A `--min-gain`, `--ci`, `--resamples`, `--seed` or `--cluster-by` without `--compare`, `--compare` without `--metric`, an output that is not a probability, a reference that is not 0/1, or a target that raised on a case exits 2 |

Calling convention: an input `{"args": [...], "kwargs": {...}}` (what `@capture` records
decode to) is called as `target(*args, **kwargs)`; any other input (provider requests,
hand-written cases) is passed as one argument. Async functions are awaited.

Export formats:

- `jsonl`: the format above; `briefcase-ai dataset import` reads it back.
- `inspect`: one inspect-ai `Sample` per line (`id`, `input`, `target`, `metadata`); load with
  `json_dataset("triage.inspect.jsonl")`. Checked by loading and running it with inspect-ai
  0.3.291.
- `lm-eval` (experimental): `--out triage.jsonl` writes the docs and `triage.yaml`, a
  `generate_until` task with `exact_match`. Checked with lm-eval 0.4.13 and its `dummy` model
  (`lm_eval --model dummy --include_path <dir> --tasks briefcase_triage_v2`); not run with a
  real model.

## How to turn it off or undo it

- Delete a dataset: `rm -r ~/.briefcase/datasets/<name>` (versions are read-only files, so
  use `rm -rf` or `chmod u+w` first).
- Delete eval records and history: `rm -r ~/.briefcase/evals`.
- Exports are plain files at the path you chose; delete them.
- Nothing runs in the background and no configuration is written.

## Limits and failure modes

- Records captured with `capture_content="hash"` or `"none"` (the default for provider and
  framework auto-instrumentation and `briefcase-ai exec`) hold no inputs or outputs; they are counted and skipped, never
  turned into empty cases. A run that would produce zero cases exits 1 and writes nothing.
- `@capture` stores reprs truncated at `max_input_chars` (default 1000). A repr that is not
  a Python literal (custom objects, truncated text) becomes `{"args_text": "..."}` and the
  case is marked `input_decoded: false`; call your target with that text or write the case
  input by hand.
- Errored or cancelled records have no recorded output: with `--reference recorded` they
  are skipped, with `--reference none` they are kept.
- Running `from-records` again on the same data writes no new version; versions are only
  ever added. An edited version file is detected (hash mismatch) and refused.
- A dataset name already used by `briefcase-ai dataset register` (evaluation-engine datasets)
  is refused; `briefcase-ai run submit` does not read local versions.
- The target runs in this process with your environment: a target that calls a paid model
  costs money per case.

## Troubleshooting

| Symptom | Do this |
|---|---|
| `error: the native sanitizer … is not available` | Install a wheel with the native core (`pip install --force-reinstall briefcase-ai`), or accept unsanitized content with `--allow-unsanitized` |
| `N of M records skipped: captured without content` | Re-capture with `briefcase.auto("<provider or framework>", capture_content="full")` (or `BRIEFCASE_CAPTURE_CONTENT=full`), `briefcase-ai exec --capture-content full -- <command>`, or `@briefcase.capture(capture_content="full")` |
| `No dataset created` | Read the skip lines; loosen `--where`, drop `status=ok`, or use `--reference none` |
| `Unchanged: same cases as NAME@vN` | The filters produced the same cases; nothing to do |
| `was modified after it was created` | Restore the file, or save the edit as a new version: `briefcase-ai dataset import <file> --name NAME` |
| `dataset import` lists `line N: …` | Fix those lines; each line is `{"input": …, "reference": …}` |
| `cannot import 'myapp' for --target` | Run from your project root or set `PYTHONPATH` |
| `has no references` | The dataset was made with `--reference none`: pass `--scorer module:function`, or export, add `reference`, import |
| `error: --fail-under with N targets does not say which must reach it` | Add `--gate TARGET` for the target that must pass, or `--no-regression BASELINE`; the message prints both commands |
| CI fails with `FAIL … pass rate … <` | `briefcase-ai dataset show NAME --cases 20` and the `Worst failures` list |
| `briefcase-ai status` shows datasets as `attention` | The last `eval run` failed a gate (`--fail-under` / `--no-regression`); re-run the `next` command it prints |
