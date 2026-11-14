"""Cognitive audit-trail regression tests. No external API calls."""
import datetime
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..",
                                      "reverie", "backend_server"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

from experiment_logger import (ExperimentLogger, scratch_snapshot,
                               set_experiment_logger, state_changes,
                               summarize_node)
from llm import client, usage
from persona.cognitive_modules import retrieve


def rows(path):
  with open(path, encoding="utf-8") as f:
    return [json.loads(line) for line in f if line.strip()]


class FakePersona:
  def save(self, target):
    os.makedirs(os.path.join(target, "associative_memory"), exist_ok=True)
    for relative in ("scratch.json", "spatial_memory.json",
                     "associative_memory/nodes.json",
                     "associative_memory/kw_strength.json",
                     "associative_memory/embeddings.json"):
      path = os.path.join(target, relative)
      with open(path, "w", encoding="utf-8") as f:
        json.dump({}, f)


class CognitiveTraceTests(unittest.TestCase):
  def tearDown(self):
    set_experiment_logger(None)

  def logger(self, root, **kwargs):
    return ExperimentLogger(root, "child", "parent", ["Rachel Nguyen"],
                            **kwargs)

  def test_disabled_trace_writes_nothing(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=False)
      self.assertIsNone(logger.log_cognition("plan", agent="Rachel Nguyen"))
      self.assertFalse(os.path.exists(os.path.join(root, "experiment",
                                                   "cognition.jsonl")))

  def test_enabled_trace_is_serializable_and_sequences_across_files(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True)
      now = datetime.datetime(2023, 2, 13, 9, 30)
      logger.set_step(12, now)
      logger.log_cognition("perceive", agent="Rachel Nguyen",
                           outputs={"tile": (1, 2), "keywords": {"noise"}})
      usage.context.update(persona="Rachel Nguyen", source="step", step=12)
      logger.log_llm([{"role": "user", "content": "decide"}], "walk", "openai",
                     "gpt-test", 0.7, 100, None, (10, 2, 0), 0.5,
                     operation="run_gpt_prompt_action")
      cognition = rows(os.path.join(root, "experiment", "cognition.jsonl"))[0]
      llm = rows(os.path.join(root, "experiment", "llm_calls.jsonl"))[0]
      self.assertEqual(cognition["sequence"], 1)
      self.assertEqual(llm["sequence"], 2)
      self.assertEqual(cognition["simulation_time"],
                       "February 13, 2023, 09:30:00")
      self.assertEqual(llm["operation"], "run_gpt_prompt_action")

  def test_prompt_content_has_an_independent_switch(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True, capture_prompts=False)
      logger.log_llm([{"role": "user", "content": "private prompt"}],
                     "private answer", "openai", "gpt-test", 0, 10, None,
                     (1, 1, 0), 0.1)
      row = rows(os.path.join(root, "experiment", "llm_calls.jsonl"))[0]
      self.assertNotIn("messages", row["request"])
      self.assertNotIn("response", row["result"])
      self.assertEqual(row["request"]["characters"], len("private prompt"))

  def test_chat_client_records_the_actual_response_without_an_extra_call(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True, capture_prompts=True)
      logger.set_step(9, datetime.datetime(2023, 2, 13, 9))
      set_experiment_logger(logger)
      usage.context.update(persona="Rachel Nguyen", source="step", step=9)
      with patch.object(
          client, "_openai_chat",
          return_value=("selected action", (12, 3, 0))) as api_call, \
          patch.object(usage, "record"):
        result = client.chat_completion(
          [{"role": "user", "content": "choose an action"}],
          provider="openai", model="gpt-test")
      self.assertEqual(result, "selected action")
      self.assertEqual(api_call.call_count, 1)
      row = rows(os.path.join(root, "experiment", "llm_calls.jsonl"))[0]
      self.assertEqual(row["result"]["response"], "selected action")
      self.assertEqual(row["usage"]["input_tokens"], 12)

  def test_sequence_continues_and_fork_discards_unsaved_future(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True)
      for step in (4, 5, 6):
        logger.set_step(step)
        logger.log_cognition("plan")
      checkpoint_root = os.path.join(root, "experiment", "checkpoints")
      os.makedirs(os.path.join(checkpoint_root, "step_00000004"))
      os.makedirs(os.path.join(checkpoint_root, "step_00000006"))
      disabled_fork = self.logger(root, trace_enabled=False)
      self.assertEqual(disabled_fork._trace_sequence, 3)
      disabled_fork.forget_trace_after(5)
      self.assertEqual([r["step"] for r in rows(os.path.join(
        root, "experiment", "cognition.jsonl"))], [4])
      self.assertTrue(os.path.isdir(os.path.join(checkpoint_root, "step_00000004")))
      self.assertFalse(os.path.exists(os.path.join(checkpoint_root, "step_00000006")))
      restarted = self.logger(root, trace_enabled=True)
      restarted.set_step(5)
      restarted.log_cognition("plan")
      self.assertEqual([r["sequence"] for r in rows(os.path.join(
        root, "experiment", "cognition.jsonl"))], [1, 2])

  def test_checkpoint_is_atomic_and_not_duplicated(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True, checkpoint_every=100)
      now = datetime.datetime(2023, 2, 13, 10)
      personas = {"Rachel Nguyen": FakePersona()}
      self.assertTrue(logger.write_checkpoint(100, now, personas))
      self.assertFalse(logger.write_checkpoint(100, now, personas))
      self.assertTrue(logger.write_checkpoint(100, now, personas, reason="save"))
      checkpoint = os.path.join(root, "experiment", "checkpoints",
                                "step_00000100")
      self.assertTrue(os.path.isfile(os.path.join(checkpoint, "checkpoint.json")))
      with open(os.path.join(checkpoint, "checkpoint.json")) as f:
        self.assertEqual(json.load(f)["reason"], "save")
      self.assertFalse(any(".tmp-" in name for name in os.listdir(
        os.path.dirname(checkpoint))))

  def test_memory_and_state_summaries_keep_debugging_fields(self):
    now = datetime.datetime(2023, 2, 13, 11)
    node = NS(node_id="node_7", type="event", created=now,
              last_accessed=now, subject="Rachel", predicate="heard",
              object="noise", description="Rachel heard construction noise",
              poignancy=8, filling=["node_2"])
    summary = summarize_node(node)
    self.assertEqual(summary["id"], "node_7")
    self.assertEqual(summary["filling"], ["node_2"])
    before = scratch_snapshot(NS(act_description="working", curr_tile=(1, 2)))
    after = scratch_snapshot(NS(act_description="talking", curr_tile=(1, 2)))
    self.assertEqual(state_changes(before, after), [{
      "path": "scratch.act_description", "before": "working", "after": "talking"}])

  def test_scored_retrieval_records_ranking_without_changing_selection(self):
    with tempfile.TemporaryDirectory() as root:
      logger = self.logger(root, trace_enabled=True,
                           retrieval_candidate_limit=10)
      logger.set_step(7, datetime.datetime(2023, 2, 13, 11))
      set_experiment_logger(logger)
      now = datetime.datetime(2023, 2, 13, 11)
      nodes = [
        NS(node_id="node_1", type="event", created=now,
           last_accessed=now - datetime.timedelta(hours=2),
           subject="Rachel", predicate="heard", object="noise",
           description="old noise", embedding_key="old noise", poignancy=3,
           filling=[]),
        NS(node_id="node_2", type="event", created=now,
           last_accessed=now - datetime.timedelta(hours=1),
           subject="Rachel", predicate="heard", object="meeting",
           description="recent meeting", embedding_key="recent meeting",
           poignancy=8, filling=[]),
      ]
      persona = NS(name="Rachel Nguyen",
                   scratch=NS(curr_time=now, recency_decay=0.99,
                              recency_w=1, relevance_w=1, importance_w=1),
                   a_mem=NS(seq_event=nodes, seq_thought=[],
                            id_to_node={node.node_id: node for node in nodes}))
      with patch.object(retrieve, "extract_relevance",
                        return_value={"node_1": 0.1, "node_2": 0.9}):
        result = retrieve.new_retrieve(persona, ["datacenter"], n_count=1)
      self.assertEqual([node.node_id for node in result["datacenter"]], ["node_2"])
      row = rows(os.path.join(root, "experiment", "cognition.jsonl"))[0]
      self.assertEqual(row["phase"], "scored_retrieve")
      self.assertEqual(row["outputs"]["selected_ids"], ["node_2"])
      self.assertEqual(row["outputs"]["candidates"][0]["memory"]["id"], "node_2")


if __name__ == "__main__":
  unittest.main()
