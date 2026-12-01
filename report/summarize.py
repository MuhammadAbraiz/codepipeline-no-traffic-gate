"""Print what happened in each case. Stops if a run is incomplete, or if the code or results differ.

Usage: python -m report.summarize alarms|fixes|rollbacks RUN.json RUN.json...
"""
import copy
import json
import sys
from pathlib import Path

from report.extract import CASES

GROUPS = {"alarms": ("missing", "ignore", "notbreaching", "warm"),
          "fixes": ("breaching", "states", "traffic", "check", "checkcrash"),
          "rollbacks": ("traffic", "check", "checkcrash")}


def without_seconds(cases):
    cases = copy.deepcopy(cases)
    for row in cases.values():
        for part in (row["first"], row["second"]):
            del part["rule"]["seconds"]
            if part["rollback"]:
                del part["rollback"]["rule"]["seconds"]
    return cases


def check(runs):
    if len(runs) < 2:
        raise ValueError("need at least 2 runs")
    for r in runs:
        if set(r["cases"]) != set(CASES):
            raise ValueError("a run is missing cases")
        if r["cases"]["warm"].get("alarm_before_second") != "OK":
            raise ValueError("warm: the alarm wasn't OK before the broken release")
        if r["code"] != runs[0]["code"]:
            raise ValueError("the runs used different code")
        if without_seconds(r["cases"]) != without_seconds(runs[0]["cases"]):
            raise ValueError("the runs gave different results")


def secs(values):
    lo, hi = min(values), max(values)
    return f"{lo} s" if lo == hi else f"{lo}-{hi} s"


def lines(group, runs):
    yield f"Real AWS, us-west-2: {len(runs)} runs, same code, same results"
    for case in GROUPS[group]:
        row = runs[0]["cases"][case]
        yield ""
        yield case + (f" (alarm before the broken release: {row['alarm_before_second']})" if case == "warm" else "")
        if group != "rollbacks":
            for part, name in (("first", "good"), ("second", row["second_code"])):
                p = row[part]
                took = secs([r["cases"][case][part]["rule"]["seconds"] for r in runs])
                label = "1st release" if part == "first" else "2nd release"
                yield f"  {label} ({name}): {p['status']}, rule {p['rule']['status']} in {took}" + (
                    f", saw {p['rule']['said']}" if p["rule"]["said"] else "")
        s = row["second"]
        if s["rollback"]:
            took = secs([r["cases"][case]["second"]["rollback"]["rule"]["seconds"] for r in runs])
            rb = s["rollback"]
            yield f"  rollback: {rb['status']}, its rule {rb['rule']['status']} in {took}" + (
                f", saw {rb['rule']['said']}" if rb["rule"]["said"] else "")
        else:
            yield "  rollback: none"
        yield (f"  live: v{s['version'][0]} -> v{s['version'][1]}, "
               f"{'same code as' if s['same_code_as_before'] else 'different code from'} before, "
               f"final call {'FAILED' if row['final_call_failed'] else 'worked'}")


def main(group, *files):
    runs = [json.loads(Path(f).read_text()) for f in files]
    check(runs)
    print("\n".join(lines(group, runs)))


if __name__ == "__main__":
    main(*sys.argv[1:])
