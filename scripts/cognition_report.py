#!/usr/bin/env python3
"""Read a simulation's cognitive audit trail without calling an LLM."""
import argparse
import collections
import json
import os
import sys


REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_STORAGE = os.path.join(REPO, "environment", "frontend_server", "storage")


def read_jsonl(path):
  result = []
  try:
    with open(path, encoding="utf-8") as f:
      for line_number, line in enumerate(f, 1):
        try:
          row = json.loads(line)
          if isinstance(row, dict):
            result.append(row)
        except json.JSONDecodeError:
          print(f"warning: ignored incomplete row {line_number} in {path}",
                file=sys.stderr)
  except OSError:
    pass
  return result


def load_records(run_dir):
  experiment = os.path.join(run_dir, "experiment")
  records = read_jsonl(os.path.join(experiment, "cognition.jsonl"))
  records += read_jsonl(os.path.join(experiment, "llm_calls.jsonl"))
  return sorted(records, key=lambda row: row.get("sequence", 0))


def select(records, step=None, from_step=None, to_step=None, agent=None,
           phase=None, llm=False):
  selected = []
  agent_query = agent.casefold() if agent else None
  for row in records:
    row_step = row.get("step")
    if step is not None and row_step != step:
      continue
    if from_step is not None and (row_step is None or row_step < from_step):
      continue
    if to_step is not None and (row_step is None or row_step > to_step):
      continue
    if agent_query and agent_query not in str(row.get("agent") or "").casefold():
      continue
    is_llm = "kind" in row
    if llm and not is_llm:
      continue
    if phase and str(row.get("phase") or row.get("operation") or "") != phase:
      continue
    selected.append(row)
  return selected


def summary(records, run_name):
  steps = [row["step"] for row in records if isinstance(row.get("step"), int)]
  phases = collections.Counter(row.get("phase") or row.get("kind") or "unknown"
                               for row in records)
  agents = collections.Counter(row.get("agent") or "(system)" for row in records)
  runs = collections.Counter(row.get("run") or "unknown" for row in records)
  print(f"Cognitive trace: {run_name}")
  print(f"Records: {len(records)}")
  print(f"Steps: {min(steps) if steps else '-'} to {max(steps) if steps else '-'}")
  print("Lineage: " + ", ".join(f"{name} ({count})" for name, count in runs.items()))
  print("\nPhases:")
  for name, count in phases.most_common():
    print(f"  {name}: {count}")
  print("\nAgents:")
  for name, count in agents.most_common():
    print(f"  {name}: {count}")


def _print_json(label, value):
  if value in (None, {}, []):
    return
  text = json.dumps(value, ensure_ascii=False, indent=2)
  print(f"  {label}: {text.replace(chr(10), chr(10) + '  ')}")


def detail(records, include_prompts=False):
  for row in records:
    label = row.get("phase") or row.get("operation") or row.get("kind") or "record"
    print(f"\n[{row.get('sequence', '?')}] step {row.get('step', '?')} | "
          f"{row.get('simulation_time') or '-'} | {row.get('agent') or 'system'} "
          f"| {label} | {row.get('status', 'ok')}")
    if "kind" in row:
      print(f"  {row.get('provider')}/{row.get('model')} | "
            f"{row.get('usage', {}).get('seconds', 0)}s | "
            f"tokens {row.get('usage', {}).get('input_tokens', 0)} in / "
            f"{row.get('usage', {}).get('output_tokens', 0)} out")
      request = dict(row.get("request") or {})
      result = dict(row.get("result") or {})
      if not include_prompts:
        request.pop("messages", None)
        request.pop("text", None)
        result.pop("response", None)
      _print_json("request", request)
      _print_json("result", result)
      _print_json("error", row.get("error"))
    else:
      _print_json("inputs", row.get("inputs"))
      _print_json("outputs", row.get("outputs"))
      _print_json("changes", row.get("changes"))
      _print_json("error", row.get("error"))


def parser():
  p = argparse.ArgumentParser(
    description="Summarize or inspect a run's cognition.jsonl and llm_calls.jsonl")
  p.add_argument("simulation", help="simulation folder name")
  p.add_argument("--storage", default=DEFAULT_STORAGE,
                 help="storage directory (defaults to this checkout's storage)")
  p.add_argument("--step", type=int, help="show exactly one simulation step")
  p.add_argument("--from-step", type=int)
  p.add_argument("--to-step", type=int)
  p.add_argument("--agent", help="case-insensitive agent-name substring")
  p.add_argument("--phase", help="exact cognitive phase or LLM operation")
  p.add_argument("--llm", action="store_true", help="show only API calls")
  p.add_argument("--all", action="store_true", help="print all matching records")
  p.add_argument("--include-prompts", action="store_true",
                 help="display captured prompt/response content")
  p.add_argument("--json", action="store_true", help="emit selected rows as JSON")
  return p


def main(argv=None):
  args = parser().parse_args(argv)
  run_dir = os.path.join(os.path.abspath(args.storage), args.simulation)
  records = load_records(run_dir)
  if not records:
    print(f"No cognitive trace found under {run_dir}/experiment", file=sys.stderr)
    return 1
  has_filter = any((args.step is not None, args.from_step is not None,
                    args.to_step is not None, args.agent, args.phase, args.llm))
  if not has_filter and not args.all and not args.json:
    summary(records, args.simulation)
    print("\nAdd --step, --agent, --phase, --llm, or --all for details.")
    return 0
  chosen = select(records, args.step, args.from_step, args.to_step,
                  args.agent, args.phase, args.llm)
  if args.json:
    json.dump(chosen, sys.stdout, ensure_ascii=False, indent=2)
    print()
  else:
    detail(chosen, include_prompts=args.include_prompts)
    print(f"\n{len(chosen)} record(s).")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
