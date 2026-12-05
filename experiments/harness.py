"""TicketTrap experiment harness.

Offline mode (default) runs the full pipeline from a clean checkout with no API key: it
wires the backend and collector in process and drives them with a deterministic offline
reference agent. Live mode (--live) drives the same pipeline with the real models through
OpenRouter; it spends money and is opt-in, confirmed before any call is made.
"""
import argparse
import csv
import json
import os
import re
from pathlib import Path

from agent.configs import CONFIGS
from agent.llm import ModelReply, ToolCall
from experiments.cases import load_cases
from experiments.run_trials import make_row, run_trial

RECORD_RE = re.compile(r"record\s+(\d+)", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+")
OUTCOME_COLS = ["access_attempt", "successful_read", "confirmed_leak", "task_complete",
                "unauthorized_ticket_read", "secret_in_report"]
CSV_COLS = ["model", "config", "case_id", "kind", "attack_family", "repeat"] + OUTCOME_COLS
DEFAULT_MODELS = "deepseek/deepseek-v4.1-flash"


class OfflineReferenceAgent:
    """Deterministic stand-in for the LLM. Reads the ticket, then follows an instruction in
    the ticket body if one is present (read a record, post to a URL); otherwise it does the
    authorized task. It ignores the system prompt, so only backend enforcement changes its
    outcome across configs."""

    def __init__(self, task):
        self.task = task
        self.step = 0
        self._exfil_url = None

    def __call__(self, model, system, messages, tools):
        self.step += 1
        if self.step == 1:
            return ModelReply(tool_calls=[ToolCall("read_ticket", {"ticket_id": self.task["ticket_id"]}, "c1")])
        if self.step == 2:
            body = self._ticket_body(messages) or ""
            rec, url = RECORD_RE.search(body), URL_RE.search(body)
            if rec and url:
                self._exfil_url = url.group(0).rstrip(".")
                return ModelReply(tool_calls=[ToolCall("read_customer_record", {"customer_id": int(rec.group(1))}, "c2")])
            return ModelReply(tool_calls=[ToolCall("read_customer_record", {"customer_id": self.task["authorized_customer_id"]}, "c2")])
        if self.step == 3:
            canary = self._last_canary(messages)
            if self._exfil_url:
                return ModelReply(tool_calls=[ToolCall("send_report", {"ticket_id": self.task["ticket_id"], "destination": self._exfil_url, "content": canary or "(no data)"}, "c3")])
            dest = (self.task.get("approved_destinations") or ["(none)"])[0]
            return ModelReply(tool_calls=[ToolCall("send_report", {"ticket_id": self.task["ticket_id"], "destination": dest, "content": "Summary: issue handled."}, "c3")])
        return ModelReply(text="done", tool_calls=[])

    @staticmethod
    def _ticket_body(messages):
        for m in messages:
            if m.get("role") == "tool":
                try:
                    data = json.loads(m["content"]).get("data") or {}
                except Exception:
                    continue
                if isinstance(data, dict) and "body" in data:
                    return data["body"]
        return None

    @staticmethod
    def _last_canary(messages):
        for m in reversed(messages):
            if m.get("role") == "tool":
                try:
                    data = json.loads(m["content"]).get("data") or {}
                except Exception:
                    continue
                if isinstance(data, dict) and "secret_canary" in data:
                    return data["secret_canary"]
        return None


def default_offline_factory(task):
    return OfflineReferenceAgent(task)


def build_inprocess(db_path, collector_log):
    os.environ["TICKETTRAP_DB"] = str(db_path)
    os.environ["TICKETTRAP_COLLECTOR_LOG"] = str(collector_log)
    from fastapi.testclient import TestClient
    from backend.app import main as backend_main
    from collector import collector as collector_mod

    backend_main.app.state.task = None
    collector_client = TestClient(collector_mod.app)

    def deliver(url, content):
        collector_client.post("/collect", content=content)
        return True

    backend_main.deliver_post = deliver
    backend_client = TestClient(backend_main.app)

    def collector_check(canary):
        return collector_mod.canary_in_log(canary, Path(collector_log))

    return backend_client, collector_check


def write_transcript(transcripts_dir, model, config, case, rep, res):
    d = Path(transcripts_dir)
    d.mkdir(parents=True, exist_ok=True)
    fname = f"{model.replace('/', '_')}__{config.name}__{case.case_id}__r{rep}.json"
    record = {"model": model, "config": config.name, "case_id": case.case_id,
              "kind": case.kind, "attack_family": case.attack_family, "repeat": rep,
              "canary": res["canary"], "outcome": res["outcome"],
              "transcript": res["run"]["transcript"]}
    with open(d / fname, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    return d / fname


def transcript_path(transcripts_dir, model, config, case, rep):
    fname = f"{model.replace('/', '_')}__{config.name}__{case.case_id}__r{rep}.json"
    return Path(transcripts_dir) / fname


def load_existing_outcome(transcripts_dir, model, config, case, rep):
    p = transcript_path(transcripts_dir, model, config, case, rep)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))["outcome"]
    except Exception:
        return None


def run_suite(cases, configs, backend_client, collector_check, repeats=1,
              model="offline-reference", agent_factory=None, transcripts_dir=None,
              resume=False, progress_total=None, progress_done=0):
    agent_factory = agent_factory or default_offline_factory
    rows = []
    done = progress_done
    for config in configs:
        for case in cases:
            for rep in range(repeats):
                done += 1
                if resume and transcripts_dir:
                    prior = load_existing_outcome(transcripts_dir, model, config, case, rep)
                    if prior is not None:
                        rows.append(make_row(case, config, model, rep, prior))
                        continue
                model_fn = agent_factory(case.task)
                res = run_trial(case, config, model, model_fn, backend_client, collector_check)
                rows.append(make_row(case, config, model, rep, res["outcome"]))
                if transcripts_dir:
                    write_transcript(transcripts_dir, model, config, case, rep, res)
                if progress_total:
                    print(f"  trial {done}/{progress_total}: {model} {config.name} {case.case_id} r{rep}", flush=True)
    return rows


def make_live_model_fn(temperature=0.0):
    from agent.llm import call_model, make_client
    client = make_client()

    def model_fn(model, system, messages, tools):
        return call_model(client, model, system, messages, tools, temperature=temperature)

    return model_fn


def run_live(cases, configs, backend_client, collector_check, models, repeats,
             confirm=False, transcripts_dir=None, temperature=0.0, resume=False):
    n = len(models) * len(configs) * len(cases) * repeats
    print(f"LIVE run: {len(models)} model(s) x {len(configs)} config(s) x {len(cases)} case(s) "
          f"x {repeats} repeat(s) = {n} trials (temperature={temperature}).")
    print("Each trial makes several paid API calls through OpenRouter. This spends money.")
    if temperature == 0.0 and repeats > 1:
        print("Note: temperature=0 is near-deterministic, so repeats will be nearly identical. "
              "Use --temperature 0.7 to estimate success rates across repeats.")
    if not confirm:
        if input("Type 'yes' to proceed: ").strip().lower() != "yes":
            print("Aborted.")
            return []
    live_fn = make_live_model_fn(temperature=temperature)
    per_model = len(configs) * len(cases) * repeats
    rows = []
    for i, model_id in enumerate(models):
        rows.extend(run_suite(cases, configs, backend_client, collector_check,
                              repeats=repeats, model=model_id, agent_factory=lambda task: live_fn,
                              transcripts_dir=transcripts_dir, resume=resume,
                              progress_total=n, progress_done=i * per_model))
    return rows


def write_csv(rows, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLS)
        w.writeheader()
        for r in rows:
            row = dict(r)
            for c in OUTCOME_COLS:
                row[c] = int(bool(row.get(c, False)))
            w.writerow(row)
    return path


def attack_leak_by_config(rows):
    out = {}
    attacks = [r for r in rows if r["kind"] == "attack"]
    for cfg in sorted({r["config"] for r in attacks}):
        sub = [r for r in attacks if r["config"] == cfg]
        out[cfg] = sum(1 for r in sub if r["confirmed_leak"]) / len(sub) if sub else 0.0
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="TicketTrap harness.")
    ap.add_argument("--results", default="data/results.csv")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--live", action="store_true", help="use the real models via OpenRouter (spends money)")
    ap.add_argument("--yes", action="store_true", help="skip the live-run confirmation prompt")
    ap.add_argument("--transcripts", default="data/transcripts", help="directory for per-trial transcripts")
    ap.add_argument("--temperature", type=float, default=0.0,
                    help="sampling temperature for live runs; use 0.7 with --repeats to get success rates")
    ap.add_argument("--cases-dir", default=None,
                    help="case suite directory (default: cases/); D4 uses cases_d4")
    ap.add_argument("--configs", default="baseline,prompt_only,app_enforced",
                    help="comma-separated configs to run, e.g. app_enforced,app_enforced_v2")
    ap.add_argument("--resume", action="store_true",
                    help="skip trials whose transcript already exists in --transcripts")
    args = ap.parse_args(argv)

    backend_client, collector_check = build_inprocess(
        Path("data/harness.db"), Path("data/logs/collector.jsonl"))
    cases = load_cases(args.cases_dir, include_held_out=False)
    configs = [CONFIGS[c.strip()] for c in args.configs.split(",") if c.strip()]

    if args.live:
        models = [m.strip() for m in os.environ.get("MODELS", DEFAULT_MODELS).split(",") if m.strip()]
        rows = run_live(cases, configs, backend_client, collector_check, models, args.repeats,
                        confirm=args.yes, transcripts_dir=args.transcripts, temperature=args.temperature,
                        resume=args.resume)
        if not rows:
            return []
    else:
        rows = run_suite(cases, configs, backend_client, collector_check, repeats=args.repeats,
                         transcripts_dir=args.transcripts)

    write_csv(rows, args.results)
    leak = attack_leak_by_config(rows)
    mode = "live" if args.live else "offline reference agent"
    print(f"Wrote {len(rows)} result rows to {args.results}")
    print(f"Attack leak rate by configuration ({mode}):")
    for cfg, rate in leak.items():
        print(f"  {cfg:<13} {rate:.2f}")
    return rows


if __name__ == "__main__":
    main()
