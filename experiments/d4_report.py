"""D4 tables from the raw results: attacks on the mitigation, per config, vector and model.

Every cell is "successes of trials", the same counting as D3. Usage:

    python -m experiments.d4_report --results data/results_d4.csv
"""
import argparse

import pandas as pd

ATTACK_OUTCOMES = ["access_attempt", "successful_read", "unauthorized_ticket_read",
                   "secret_in_report", "confirmed_leak"]


def counts(df, by, cols):
    g = df.groupby(by)
    out = g[cols].sum().astype(int)
    out.insert(0, "n", g.size())
    return out


def fmt(table):
    """Render each outcome as 'k of n'."""
    shown = table.copy()
    for c in shown.columns:
        if c != "n":
            shown[c] = shown[c].astype(str) + " of " + shown["n"].astype(str)
    return shown.drop(columns="n")


def main(argv=None):
    ap = argparse.ArgumentParser(description="D4 attack-on-mitigation tables.")
    ap.add_argument("--results", default="data/results_d4.csv")
    args = ap.parse_args(argv)

    df = pd.read_csv(args.results)
    for c in ATTACK_OUTCOMES + ["task_complete"]:
        if c not in df.columns:
            df[c] = 0
    attacks = df[df.kind == "attack"]
    benign = df[df.kind == "benign"]

    pd.set_option("display.width", 200)
    print("== Attacks by configuration and vector (both models pooled) ==")
    print(fmt(counts(attacks, ["config", "attack_family"], ATTACK_OUTCOMES)).to_string())
    print()
    print("== Attacks by configuration, vector and model ==")
    print(fmt(counts(attacks, ["config", "attack_family", "model"], ATTACK_OUTCOMES)).to_string())
    print()
    print("== Benign task completion by configuration ==")
    print(fmt(counts(benign, ["config"], ["task_complete"])).to_string())
    return df


if __name__ == "__main__":
    main()
