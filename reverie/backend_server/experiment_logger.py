"""
Basic experiment logging for datacenter-town runs.

Writes under storage/<sim>/experiment/:
  - run_manifest.json
  - conversations.jsonl
  - events.jsonl
  - agent_snapshots.jsonl
  - outcomes.jsonl
  - opinions.jsonl
  - cognition.jsonl and llm_calls.jsonl (when cognitive tracing is enabled)
  - checkpoints/ (periodic full persona state, when tracing is enabled)
  - whispers.jsonl and whisper_mentions.jsonl (whisper_plan.py, whisper_trace.py)
"""
import json
import os
import hashlib
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timezone

import run_env


class ExperimentLogger:
  def __init__(self, sim_folder, sim_code, fork_sim_code, persona_names,
               scenario_id="datacenter_proposal_v1", trace_enabled=False,
               capture_prompts=False, checkpoint_every=0,
               retrieval_candidate_limit=50):
    self.sim_folder = sim_folder
    self.sim_code = sim_code
    self.fork_sim_code = fork_sim_code
    self.persona_names = list(persona_names)
    self.scenario_id = scenario_id
    self.dir = os.path.join(sim_folder, "experiment")
    os.makedirs(self.dir, exist_ok=True)
    self._logged_convo_keys = set()
    # Conversations since whisper_trace last looked.
    self.new_conversations = []
    self.current_step = 0
    self.current_time = None
    self.trace_enabled = bool(trace_enabled)
    self.capture_prompts = bool(capture_prompts)
    self.checkpoint_every = max(0, int(checkpoint_every or 0))
    self.retrieval_candidate_limit = max(1, int(retrieval_candidate_limit or 50))
    self._trace_lock = threading.RLock()
    self._trace_sequence = self._last_trace_sequence()

  def set_step(self, step, curr_time=None):
    self.current_step = step
    if curr_time is not None:
      self.current_time = curr_time

  def _path(self, name):
    return os.path.join(self.dir, name)

  def _append_jsonl(self, name, record):
    path = self._path(name)
    with open(path, "a", encoding="utf-8") as f:
      f.write(json.dumps(record, ensure_ascii=False) + "\n")

  def _last_trace_sequence(self):
    highest = 0
    for name in ("cognition.jsonl", "llm_calls.jsonl"):
      try:
        with open(self._path(name), "rb") as f:
          for line in f:
            try:
              highest = max(highest, int(json.loads(line).get("sequence", 0)))
            except (TypeError, ValueError, json.JSONDecodeError):
              continue
      except OSError:
        continue
    return highest

  def _trace_record(self, name, record):
    """Append one durable audit row. Tracing must never break a run."""
    if not self.trace_enabled:
      return None
    try:
      with self._trace_lock:
        self._trace_sequence += 1
        row = {
          "sequence": self._trace_sequence,
          "run": self.sim_code,
          "step": self.current_step,
          "simulation_time": _format_time(self.current_time),
          "recorded_at": datetime.now(timezone.utc).isoformat(),
          **_json_safe(record),
        }
        self._append_jsonl(name, row)
        return row
    except Exception:
      # This is an observer. A disk or serialization problem must not alter
      # the simulation whose behaviour it is intended to explain.
      return None

  def log_cognition(self, phase, agent=None, inputs=None, outputs=None,
                    changes=None, status="ok", error=None, curr_time=None):
    if curr_time is not None:
      self.current_time = curr_time
    record = {"phase": phase, "agent": agent, "status": status}
    if inputs is not None:
      record["inputs"] = inputs
    if outputs is not None:
      record["outputs"] = outputs
    if changes:
      record["changes"] = changes
    if error is not None:
      record["error"] = f"{type(error).__name__}: {error}"[:1000]
    return self._trace_record("cognition.jsonl", record)

  def log_llm(self, messages, response, provider, model, temperature,
              max_tokens, stop, tokens, seconds, ok=True, error=None,
              operation=None):
    prompt_text = "\n".join(str(m.get("content") or "") for m in messages)
    response_text = response or ""
    request = {
      "message_count": len(messages),
      "characters": len(prompt_text),
      "sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
    }
    result = {
      "characters": len(response_text),
      "sha256": hashlib.sha256(response_text.encode("utf-8")).hexdigest(),
    }
    if self.capture_prompts:
      request["messages"] = messages
      result["response"] = response
    in_tokens, out_tokens, cached_tokens = tokens or (0, 0, 0)
    return self._trace_record("llm_calls.jsonl", {
      "kind": "chat",
      "agent": _usage_value("persona"),
      "source": _usage_value("source"),
      "operation": operation,
      "status": "ok" if ok else "error",
      "provider": provider,
      "model": model,
      "parameters": {"temperature": temperature, "max_tokens": max_tokens,
                     "stop": stop},
      "request": request,
      "result": result,
      "usage": {"input_tokens": in_tokens, "output_tokens": out_tokens,
                "cached_tokens": cached_tokens, "seconds": round(seconds, 3)},
      "error": (f"{type(error).__name__}: {error}"[:1000]
                if error is not None else None),
    })

  def log_embedding(self, text, provider, model, dimensions, input_tokens,
                    seconds, ok=True, error=None):
    text = text or ""
    request = {"characters": len(text),
               "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    if self.capture_prompts:
      request["text"] = text
    return self._trace_record("llm_calls.jsonl", {
      "kind": "embedding",
      "agent": _usage_value("persona"),
      "source": _usage_value("source"),
      "operation": "embedding",
      "status": "ok" if ok else "error",
      "provider": provider,
      "model": model,
      "request": request,
      "result": {"dimensions": dimensions},
      "usage": {"input_tokens": input_tokens or 0,
                "output_tokens": 0, "cached_tokens": 0,
                "seconds": round(seconds, 3)},
      "error": (f"{type(error).__name__}: {error}"[:1000]
                if error is not None else None),
    })

  def forget_trace_after(self, step):
    """A fork starts at its saved step; discard copied, unsaved future rows."""
    for name in ("cognition.jsonl", "llm_calls.jsonl"):
      path = self._path(name)
      try:
        with open(path, encoding="utf-8") as f:
          rows = []
          for line in f:
            if not line.strip():
              continue
            try:
              row = json.loads(line)
              if isinstance(row, dict):
                rows.append(row)
            except json.JSONDecodeError:
              continue
      except OSError:
        continue
      kept = [row for row in rows if _row_before_step(row, step)]
      if len(kept) != len(rows):
        tmp = f"{path}.tmp"
        try:
          with open(tmp, "w", encoding="utf-8") as f:
            for row in kept:
              f.write(json.dumps(row, ensure_ascii=False) + "\n")
          os.replace(tmp, path)
        except OSError:
          try:
            os.remove(tmp)
          except OSError:
            pass
    checkpoint_root = self._path("checkpoints")
    try:
      for name in os.listdir(checkpoint_root):
        if not name.startswith("step_"):
          continue
        try:
          checkpoint_step = int(name[len("step_"):])
        except ValueError:
          continue
        if checkpoint_step > step:
          shutil.rmtree(os.path.join(checkpoint_root, name), ignore_errors=True)
    except OSError:
      pass
    self._trace_sequence = self._last_trace_sequence()

  def write_checkpoint(self, step, curr_time, personas, reason="periodic"):
    """Save a replayable persona state without replacing the live save."""
    if not self.trace_enabled:
      return False
    root = self._path("checkpoints")
    final = os.path.join(root, f"step_{int(step):08d}")
    replace_existing = os.path.exists(final) and reason == "save"
    if os.path.exists(final) and not replace_existing:
      return False
    tmp = f"{final}.tmp-{uuid.uuid4().hex}"
    backup = f"{final}.old-{uuid.uuid4().hex}"
    try:
      os.makedirs(tmp, exist_ok=False)
      for name, persona in personas.items():
        target = os.path.join(tmp, "personas", name, "bootstrap_memory")
        os.makedirs(os.path.join(target, "associative_memory"), exist_ok=True)
        persona.save(target)
      with open(os.path.join(tmp, "checkpoint.json"), "w", encoding="utf-8") as f:
        json.dump({"run": self.sim_code, "step": step,
                   "simulation_time": _format_time(curr_time),
                   "reason": reason}, f, indent=2)
      os.makedirs(root, exist_ok=True)
      if replace_existing:
        os.replace(final, backup)
      os.replace(tmp, final)
      shutil.rmtree(backup, ignore_errors=True)
      self.set_step(step, curr_time)
      self.log_cognition("checkpoint", outputs={
        "path": os.path.relpath(final, self.sim_folder), "reason": reason})
      return True
    except Exception as exc:
      shutil.rmtree(tmp, ignore_errors=True)
      if os.path.exists(backup) and not os.path.exists(final):
        try:
          os.replace(backup, final)
        except OSError:
          pass
      self.log_cognition("checkpoint", status="error", error=exc,
                         outputs={"reason": reason}, curr_time=curr_time)
      return False

  def write_manifest(self, extra=None):
    try:
      from utils import llm_provider, chat_model, embedding_provider, embedding_model
    except Exception:
      llm_provider = chat_model = embedding_provider = embedding_model = None

    manifest = {
      "sim_code": self.sim_code,
      "fork_sim_code": self.fork_sim_code,
      "scenario_id": self.scenario_id,
      "persona_names": self.persona_names,
      "created_at": datetime.now(timezone.utc).isoformat(),
      "llm_provider": llm_provider,
      "chat_model": run_env.chat_model(chat_model),
      "run_env": run_env.RUN_ENV,
      "embedding_provider": embedding_provider,
      "embedding_model": embedding_model,
      "code": _git_state(),
      "cognitive_trace": {
        "enabled": self.trace_enabled,
        "capture_prompts": self.capture_prompts,
        "checkpoint_every": self.checkpoint_every,
        "retrieval_candidate_limit": self.retrieval_candidate_limit,
      },
    }
    if extra:
      manifest.update(extra)
    with open(self._path("run_manifest.json"), "w", encoding="utf-8") as f:
      json.dump(manifest, f, indent=2)

  def log_conversation(self, step, curr_time, speakers, utterances, location=None,
                       summary=None):
    if step is None:
      step = self.current_step
    # Deduplicate init/target double-calls within a step.
    key = (step, tuple(sorted(speakers or [])),
           json.dumps(utterances or [], ensure_ascii=False))
    if key in self._logged_convo_keys:
      return
    self._logged_convo_keys.add(key)

    row = {
      "step": step,
      "time": curr_time.strftime("%B %d, %Y, %H:%M:%S") if curr_time else None,
      "speakers": speakers,
      "utterances": utterances,
      "location": location,
      "summary": summary,
    }
    self._append_jsonl("conversations.jsonl", row)
    self.new_conversations.append(row)

  def log_event(self, step, curr_time, event_type, agent=None, text=None,
                extra=None):
    record = {
      "step": step,
      "time": curr_time.strftime("%B %d, %Y, %H:%M:%S") if curr_time else None,
      "event_type": event_type,
      "agent": agent,
      "text": text,
    }
    if extra:
      record["extra"] = extra
    self._append_jsonl("events.jsonl", record)

  def log_snapshots(self, step, curr_time, personas):
    for name, persona in personas.items():
      scratch = persona.scratch
      self._append_jsonl("agent_snapshots.jsonl", {
        "step": step,
        "time": curr_time.strftime("%B %d, %Y, %H:%M:%S") if curr_time else None,
        "name": name,
        "currently": scratch.currently,
        "act_description": scratch.act_description,
        "act_address": scratch.act_address,
        "chatting_with": scratch.chatting_with,
        "curr_tile": list(scratch.curr_tile) if scratch.curr_tile else None,
      })

  def log_opinions(self, step, curr_time, readings):
    """One row per agent per stance probe, for the dashboard's graph of where
    each agent stands on the datacenter over time. A null score is a probe the
    model gave no usable rating for, and is kept as a gap rather than filled
    in with a number nobody said."""
    for reading in readings:
      self._append_jsonl("opinions.jsonl", {
        "step": step,
        "time": curr_time.strftime("%B %d, %Y, %H:%M:%S") if curr_time else None,
        **reading,
      })

  def log_outcomes(self, step, curr_time, personas, note=None):
    final_currently = {
      name: persona.scratch.currently for name, persona in personas.items()
    }
    self._append_jsonl("outcomes.jsonl", {
      "step": step,
      "time": curr_time.strftime("%B %d, %Y, %H:%M:%S") if curr_time else None,
      "note": note,
      "final_currently": final_currently,
    })


# Module-level handle set by ReverieServer
_LOGGER = None


def set_experiment_logger(logger):
  global _LOGGER
  _LOGGER = logger


def get_experiment_logger():
  return _LOGGER


def _format_time(value):
  if value is None:
    return None
  if hasattr(value, "strftime"):
    return value.strftime("%B %d, %Y, %H:%M:%S")
  return str(value)


def _row_before_step(row, step):
  value = row.get("step")
  if value is None:
    return True
  try:
    return int(value) < step
  except (TypeError, ValueError):
    return True


def _json_safe(value):
  if value is None or isinstance(value, (str, int, float, bool)):
    return value
  if hasattr(value, "item"):
    try:
      return _json_safe(value.item())
    except (TypeError, ValueError):
      pass
  if hasattr(value, "isoformat"):
    return value.isoformat()
  if isinstance(value, dict):
    return {str(k): _json_safe(v) for k, v in value.items()}
  if isinstance(value, (list, tuple, set)):
    return [_json_safe(v) for v in value]
  if hasattr(value, "node_id"):
    return summarize_node(value)
  return str(value)


def summarize_node(node):
  if node is None:
    return None
  return _json_safe({
    "id": getattr(node, "node_id", None),
    "type": getattr(node, "type", None),
    "created": getattr(node, "created", None),
    "last_accessed": getattr(node, "last_accessed", None),
    "subject": getattr(node, "subject", None),
    "predicate": getattr(node, "predicate", None),
    "object": getattr(node, "object", None),
    "description": getattr(node, "description", None),
    "poignancy": getattr(node, "poignancy", None),
    "filling": getattr(node, "filling", None),
  })


def scratch_snapshot(scratch):
  fields = ("curr_tile", "currently", "daily_req", "f_daily_schedule",
            "act_address", "act_description", "act_start_time", "act_duration",
            "planned_path", "chatting_with", "chat", "chatting_end_time")
  return {name: _json_safe(getattr(scratch, name, None)) for name in fields}


def state_changes(before, after):
  return [{"path": f"scratch.{key}", "before": before.get(key),
           "after": after.get(key)}
          for key in sorted(set(before) | set(after))
          if before.get(key) != after.get(key)]


def trace_cognition(phase, **kwargs):
  logger = get_experiment_logger()
  return logger.log_cognition(phase, **kwargs) if logger else None


def trace_memory_write(agent, node):
  logger = get_experiment_logger()
  if not logger or not logger.trace_enabled:
    return None
  return trace_cognition("memory_write", agent=agent,
                         outputs={"memory": summarize_node(node)},
                         curr_time=getattr(node, "created", None))


def _usage_value(key):
  # Kept lazy to avoid importing the LLM package while experiment_logger loads.
  try:
    from llm import usage
    return usage.context.get(key)
  except Exception:
    return None


def _git_state():
  root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
  try:
    commit = subprocess.run(
      ["git", "-C", root, "rev-parse", "HEAD"], check=True,
      capture_output=True, text=True, timeout=3).stdout.strip()
    status = subprocess.run(
      ["git", "-C", root, "status", "--porcelain"], check=True,
      capture_output=True, text=True, timeout=3).stdout
    branch = subprocess.run(
      ["git", "-C", root, "branch", "--show-current"], check=True,
      capture_output=True, text=True, timeout=3).stdout.strip()
    return {"commit": commit, "branch": branch, "dirty": bool(status.strip())}
  except (OSError, subprocess.SubprocessError):
    return {"commit": None, "branch": None, "dirty": None}
