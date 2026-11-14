"""Offline cognition report tests."""
import importlib.util
import json
import os
import tempfile
import unittest

SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..",
                                     "cognition_report.py"))
SPEC = importlib.util.spec_from_file_location("cognition_report", SCRIPT)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


class CognitionReportTests(unittest.TestCase):
  def records(self):
    return [
      {"sequence": 3, "step": 11, "agent": "Marcus Williams", "phase": "plan"},
      {"sequence": 1, "step": 10, "agent": "Rachel Nguyen", "phase": "perceive"},
      {"sequence": 2, "step": 10, "agent": "Rachel Nguyen", "kind": "chat",
       "operation": "run_gpt_prompt_decide_to_talk"},
    ]

  def test_filters_steps_agents_phases_and_llm_calls(self):
    records = self.records()
    self.assertEqual(len(report.select(records, step=10)), 2)
    self.assertEqual(len(report.select(records, agent="rachel")), 2)
    self.assertEqual(report.select(records, phase="plan")[0]["step"], 11)
    self.assertEqual(report.select(records, llm=True)[0]["kind"], "chat")

  def test_load_combines_files_in_sequence_order_and_ignores_partial_row(self):
    with tempfile.TemporaryDirectory() as root:
      experiment = os.path.join(root, "experiment")
      os.makedirs(experiment)
      with open(os.path.join(experiment, "cognition.jsonl"), "w") as f:
        f.write(json.dumps(self.records()[0]) + "\n{partial")
      with open(os.path.join(experiment, "llm_calls.jsonl"), "w") as f:
        f.write(json.dumps(self.records()[1]) + "\n")
      loaded = report.load_records(root)
      self.assertEqual([row["sequence"] for row in loaded], [1, 3])


if __name__ == "__main__":
  unittest.main()
