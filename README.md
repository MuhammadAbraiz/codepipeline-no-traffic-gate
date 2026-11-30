# CodePipeline release checks with no traffic

Can a broken Lambda release pass a CodePipeline On Success check because nobody called it? This project tests nine setups on real AWS (us-west-2):
seven alarm setups and two that use a Lambda check.

AWS's docs already say that OK and INSUFFICIENT_DATA pass On Success alarm conditions. The tests confirm that, then compare possible fixes.

## Results (3 runs, same code, same results apart from timing)

| Case | Good release | Broken release | Code live at the end |
|---|---|---|---|
| `missing`, `ignore`, `notbreaching` | passed | passed | broken |
| `warm`: alarm already OK | passed | passed | broken |
| `breaching` | failed | failed, no rollback | broken |
| `states`: `AlarmStates=ALARM,INSUFFICIENT_DATA` | failed | failed, no rollback | broken |
| `traffic`: 5 calls, `WaitTime` 4 | passed | failed; the rollback put the good code back but shows Failed, because it checked the alarm again and it was still in ALARM | good |
| `check`: calls the new code and reports the result | passed | failed, and the rollback succeeded | good |

`checkcrash` ships the same good code twice. The second time, the check crashes before it reports a result. The release and the rollback each wait about
20 minutes, and both show Failed. The good code still works. Both releases have the same code, so the hash doesn't show which one is live.

In `breaching` and `states`, the good release failed too. That may be why there was no rollback, but the tests don't prove it.

An earlier full run used older test code and saved 8 of the 9 cases. They agree with these results, but that run isn't included here.

## Check the results offline

You need Python 3.12.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -v
.venv/bin/python -m report.summarize alarms results/public/full-{2,3,4}.json
.venv/bin/python -m report.summarize fixes results/public/full-{2,3,4}.json
```

The summary stops if a run is incomplete, or if the code or results differ. `report/extract.py` made these files from the raw results. It keeps only the
fields the summary needs. Raw results contain an AWS account ID, so they aren't included. **Don't publish yours.**

## Run on real AWS

**This costs money and creates three temporary IAM roles**, so use a test account. Read `gate/full_template.py` first. It includes:
- read access to all CloudWatch alarms in the account and Region (the alarm rule needed it in these tests)
- `codepipeline:PutJobSuccessResult` and `PutJobFailureResult` on `*`, for the check function only

Set your own AWS credentials, then:

```bash
export CONFIRM_REAL_AWS=yes IAM_ROLES_APPROVED=yes OWNER_TAG=you
export EXPECTED_ACCOUNT_ID=your-12-digit-account-id RUN_ID=$(openssl rand -hex 6)
.venv/bin/python -m gate.full my-run missing notbreaching breaching ignore warm states traffic check checkcrash
.venv/bin/python -m report.extract results/raw/my-run my-run.json
```

Use a new `RUN_ID` and run name each time. `checkcrash` adds about 40 minutes of waiting. Each run deletes its own stack and log groups, then checks for
leftovers. **If it's killed or prints `CLEANUP PROBLEM`, keep the same `RUN_ID`** and run `.venv/bin/python -m gate.cleanup down`, then
`.venv/bin/python -m gate.cleanup leftovers`. If a run is killed and you've lost the ID, it's in `results/raw/my-run/run-id.txt`.

`gate/trial.py` and `infra/template.yaml` are from the first small trial.

## Limits

One Region, one day, one `Errors` alarm, and Lambda's `AllAtOnce` deploy. The check makes one request. The bill hasn't been checked.

MIT licence.
