"""End-to-end jev-bus chain across BOTH packages, as real subprocesses.

Skipped unless jev-prune-kit is checked out nearby, so the ordinary suite stays
self-contained. Set JEV_PRUNE_KIT to point at that checkout to run it explicitly.

This is the check that matters most for the two-package contract: the unit tests verify each
side against a stub, and only this one proves that a real dedup stage and a real active-view
stage compose in one chain without destroying each other's work.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jev_context import bus  # noqa: E402
from jev_context.core import Core  # noqa: E402


def find_prune_kit() -> Path | None:
    explicit = os.environ.get("JEV_PRUNE_KIT")
    candidates = [Path(explicit)] if explicit else []
    candidates += [ROOT.parent / "jev-prune-kit", ROOT.parent / "jev-prune-kit" / "jev-prune-kit"]
    for candidate in candidates:
        if (candidate / "jev_prune" / "core.py").exists() and (candidate / "runner.py").exists():
            return candidate
    return None


PRUNE_KIT = find_prune_kit()


@unittest.skipIf(PRUNE_KIT is None, "jev-prune-kit checkout not found; set JEV_PRUNE_KIT to run")
class CrossPackageChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(PRUNE_KIT))
        sys.path.insert(0, str(PRUNE_KIT / "tests"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.workspace = self.work / "ws"
        self.workspace.mkdir()
        self.state = self.work / "state"
        self.state.mkdir()
        self.fabric_home = self.work / "fabric-home"
        self.previous = os.environ.get("JEV_BUS_HOME")
        os.environ["JEV_BUS_HOME"] = str(self.work / "bus")
        self.addCleanup(self.restore)

        import fixtures
        from jev_prune.core import assess, snapshot
        from jev_prune.fsutil import ReceiptStore

        self.fixtures = fixtures
        self.messages = fixtures.opencode_messages()
        approved = assess(snapshot("opencode", "s1", self.messages), [], fixtures.yes)
        ReceiptStore(self.state, "p1").save("s1", approved["receipts"], None)
        self.assertGreater(len(approved["receipts"]), 0, "fixture must yield a dedup receipt")
        self.register_both()

    def restore(self):
        if self.previous is None:
            os.environ.pop("JEV_BUS_HOME", None)
        else:
            os.environ["JEV_BUS_HOME"] = self.previous

    def register_both(self):
        bus.register("jev-prune-kit", [{
            "name": "jev-prune.dedup@opencode", "priority": 100, "claims": ["tool-result:read"],
            "hosts": ["opencode"],
            "transport": {"kind": "subprocess-json", "argv": [
                sys.executable, str(PRUNE_KIT / "runner.py"), "--bus-stage",
                "--state-dir", str(self.state), "--profile", "p1", "--format", "opencode"]},
        }], {h: {"rank": bus.carrier_rank("jev-prune-kit", h)} for h in ("pi", "hermes", "opencode")})
        bus.register("jev-context-fabric", [{
            "name": "jev-context.view", "priority": 200,
            "claims": ["assistant-prose", "message-remove", "system-append"], "hosts": ["*"],
            "transport": {"kind": "subprocess-json", "argv": [
                sys.executable, str(ROOT / "run.py"), "--home", str(self.fabric_home),
                "--workspace", "{workspace}", "bus-stage"]},
        }], {"opencode": {"rank": bus.carrier_rank("jev-context-fabric", "opencode"), "api": "v1"}})

    def run_chain(self, **kwargs):
        return bus.run_chain("opencode", self.messages, session="s1",
                             workspace=str(self.workspace), goal="continue the fixture task",
                             api="v1", **kwargs)

    def test_rank_table_settles_the_contested_host(self):
        self.assertEqual(bus.carrier_of("opencode"), "jev-context-fabric")
        self.assertEqual(bus.carrier_of("pi"), "jev-prune-kit")
        self.assertEqual(bus.carrier_of("hermes"), "jev-prune-kit")

    def test_dedup_and_approved_prose_view_compose(self):
        original = copy.deepcopy(self.messages)
        core = Core(self.fabric_home, self.workspace)
        try:
            context = {"session": "s1", "harness": "opencode-v1"}
            core.dispatch("prepare", {**context, "messages": self.messages})
            plan = core.dispatch("prune_plan", {**context, "goal": "fixture task", "target_chars": 1})
        finally:
            core.close()
        candidate, = plan["candidates"]
        approved_index = candidate["index"]
        self.assertNotIn(approved_index, (2, 4))
        approval = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "--home", str(self.fabric_home),
             "--workspace", str(self.workspace), "prune-apply", plan["plan_id"], "--enable-native"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(approval.returncode, 0, approval.stderr)
        self.assertTrue(json.loads(approval.stdout)["applied"])

        out, notes, _ = self.run_chain()
        remaining_indices = [i for i in range(len(original)) if i != approved_index]
        self.assertEqual(len(out), len(remaining_indices))
        earlier_result = out[remaining_indices.index(2)]
        output = earlier_result["parts"][0]["state"]["output"]
        self.assertNotIn(self.fixtures.TEXT, output)
        expected = copy.deepcopy(original)
        expected[2]["parts"][0]["state"]["output"] = output
        del expected[approved_index]
        self.assertEqual(out, expected)
        self.assertEqual(self.messages, original)
        self.assertEqual(
            [(note["stage"], note["action"]) for note in notes if note["action"] != "evidence appended"],
            [("jev-prune.dedup@opencode", "duplicate read bodies substituted"),
             ("jev-context.view", "assistant-prose removed")],
        )

    def test_evidence_is_appended_only_when_the_carrier_accepts_it(self):
        _, _, appends = self.run_chain()
        self.assertTrue(appends)
        self.assertTrue(all(a.startswith("[JEV_CONTEXT_EVIDENCE_V1]") for a in appends))
        _, _, none = self.run_chain(accepts_system_append=False)
        self.assertEqual(none, [], "a stage must not return an append the carrier refused")

    def test_plan_previews_both_packages_and_mutates_nothing(self):
        out, notes, _ = self.run_chain(op="plan")
        self.assertEqual(out, self.messages)
        packages = {n["stage"].split(".")[0] for n in notes if "stage" in n}
        self.assertIn("jev-prune", packages)
        self.assertIn("jev-context", packages)

    def test_a_dead_stage_leaves_the_other_working(self):
        registry = bus.load()
        for entry in registry["stages"]:
            if entry["package"] == "jev-prune-kit":
                entry["transport"]["argv"] = [sys.executable, "-c", "raise SystemExit(3)"]
        bus.atomic_write(bus.registry_path(), bus.dumps(registry).encode())
        out, notes, _ = bus.run_chain("opencode", self.messages, session="s1",
                                      workspace=str(self.workspace), api="v1")
        self.assertIn(self.fixtures.TEXT, json.dumps(out[2]), "the failed stage must change nothing")
        self.assertTrue(any(n["action"] == "passthrough" for n in notes))
        self.assertTrue(any(n.get("action") == "evidence appended" for n in notes),
                        "the healthy stage must still have run")


if __name__ == "__main__":
    unittest.main()
