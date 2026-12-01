# Fleet definition replacement tests exercise Publisher through the fake CLI seam.
# Covers legacy caches, lease CAS, conflict recovery and immutable fallbacks.
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import runner
from rbox.panel import publisher, view
from panel_fakes import Panels


class DefinitionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "panel.json"
        self.task = view.observation([], "box-a", [])
        self.document = view.publication(self.task, [], 60, None)
        self.fake = Panels(self.document)
        self.cache: dict[str, object] = {
            "panelId": "panel-current", "series": [1.0], "sharedBox": "box-a",
            "runId": "run-a", "definition": publisher.definition(self.document), "renewedAt": 100}
        publisher.save(self.path, self.cache)
        seam = patch.object(runner, "run", side_effect=self.fake.run)
        seam.start()
        self.addCleanup(seam.stop)

    def changed(self) -> dict[str, object]:
        # A shared-box label changes only spec; live data is excluded from fingerprint.
        return {**self.task, "seriesLabel": "box-b free GiB"}

    def test_spec_replacement_preserves_legacy_cache_and_exact_cas(self) -> None:
        for lease, expected in (("1970-01-01T00:01:40Z", None),
                                ("1970-01-01T00:03:20Z", "epoch-a"), (None, None)):
            with self.subTest(lease=lease):
                publisher.save(self.path, self.cache)
                self.fake.state["leaseExpiresAt"] = lease
                self.fake.document = copy.deepcopy(self.document)
                self.fake.document["sessionId"] = "resolved-session"
                self.fake.document["lifecycle"]["taskState"] = "running"
                self.fake.revision = 3
                self.fake.successful.clear()
                producer = publisher.Publisher(self.path)
                producer.observe(self.changed(), [], "box-b", now=100)
                body = self.fake.bodies[-1]
                self.assertEqual(set(body), {"protocolVersion", "expectedMetadataVersion",
                    "expectedDefinitionRevision", "expectedEpoch", "expectedState", "catalogId",
                    "catalogVersion", "spec", "stateSchema", "initialState"})
                self.assertEqual((body["expectedMetadataVersion"], body["expectedDefinitionRevision"]), (4, 3))
                self.assertEqual(body["expectedEpoch"], expected)
                self.assertEqual(body["expectedState"], {"epoch": "epoch-a", "sequence": 7})
                self.assertEqual(body["initialState"], {"task": self.changed()})
                self.assertEqual(body["spec"], view.publication(self.changed(), [], 60, None)["spec"])
                self.assertEqual(producer.cache["panelId"], "panel-current")
                self.assertEqual(producer.cache["runId"], "run-a")
                self.assertEqual(producer.cache["renewedAt"], 100)
        self.assertFalse(self.fake.actions("publish"))
        self.assertFalse(self.fake.actions("complete"))

    def test_unchanged_layout_never_replaces_definition(self) -> None:
        producer = publisher.Publisher(self.path)
        producer.observe(self.task, [], "box-a", now=100)
        producer.observe(self.task, [], "box-a", now=101)
        self.assertFalse(self.fake.actions("definition"))
        self.assertEqual(len(self.fake.actions("list")), 1)

    def test_repeated_layout_cycle_uses_distinct_successful_definition_keys(self) -> None:
        producer = publisher.Publisher(self.path)
        for task in (self.changed(), self.task, self.changed()):
            producer.observe(task, [], "box-a", now=100)
            self.assertEqual(producer.cache["panelId"], "panel-current")
        definitions = self.fake.actions("definition")
        self.assertEqual(len(definitions), 3)
        self.assertEqual(len({args[4] for args in definitions}), 3)
        self.assertEqual(len(self.fake.successful), 3)
        self.assertEqual(self.fake.revision, 6)
        self.assertFalse(self.fake.actions("complete"))
        self.assertFalse(self.fake.actions("publish"))

    def test_conflicts_reread_cas_once_and_scope_key_to_refreshed_revision(self) -> None:
        for fault in ("revision_conflict", "state_conflict", "fenced_epoch"):
            with self.subTest(fault=fault):
                publisher.save(self.path, self.cache)
                self.fake.document = copy.deepcopy(self.document)
                self.fake.calls.clear()
                self.fake.successful.clear()
                self.fake.faults = [fault]
                publisher.Publisher(self.path).observe(self.changed(), [], "box-b", now=100)
                definitions = self.fake.actions("definition")
                self.assertEqual(len(definitions), 2)
                self.assertEqual(definitions[0][4] == definitions[1][4], fault != "revision_conflict")
                self.assertEqual(len(self.fake.actions("show")), 2)
                self.assertEqual(len(self.fake.actions("state")), 2)
                self.assertEqual(self.fake.bodies[-1]["expectedDefinitionRevision"],
                                 self.fake.bodies[-2]["expectedDefinitionRevision"] +
                                 (1 if fault == "revision_conflict" else 0))
                self.assertEqual(len(self.fake.successful), 1)

    def test_failed_replacement_keeps_fingerprint_and_raises_after_retry(self) -> None:
        for faults in (["state_conflict", "state_conflict"], ["invalid_spec"]):
            with self.subTest(faults=faults):
                self.fake.faults = list(faults)
                self.fake.calls.clear()
                producer = publisher.Publisher(self.path)
                with self.assertRaisesRegex(RuntimeError, faults[-1]):
                    producer.observe(self.changed(), [], "box-b", now=100)
                self.assertEqual(len(self.fake.actions("definition")), len(faults))
                self.assertEqual(publisher.read(self.path), self.cache)
                self.assertEqual(producer.cache, self.cache)
                self.assertFalse(self.fake.actions("publish"))
                self.assertFalse(self.fake.actions("complete"))
                self.assertEqual(self.fake.successful, {})

    def test_fake_replays_only_identical_successful_commands(self) -> None:
        publisher.Publisher(self.path).observe(self.changed(), [], "box-b", now=100)
        body = copy.deepcopy(self.fake.bodies[-1])
        path = self.path.parent / "definition.json"
        path.write_text(json.dumps(body))
        args = [*self.fake.actions("definition")[-1][:-1], str(path)]
        revision, document = self.fake.revision, copy.deepcopy(self.fake.document)
        self.assertEqual(self.fake.run(args).code, 0)
        self.assertEqual((self.fake.revision, self.fake.document), (revision, document))
        body["expectedDefinitionRevision"] = revision
        path.write_text(json.dumps(body))
        result = self.fake.run(args)
        self.assertEqual(result.code, 1)
        self.assertEqual(result.stderr, b"idempotency_conflict")
        self.assertEqual((self.fake.revision, self.fake.document), (revision, document))
        self.assertEqual(len(self.fake.successful), 1)

    def test_ended_definition_falls_back_to_new_panel(self) -> None:
        self.fake.faults = ["panel_ended"]
        producer = publisher.Publisher(self.path)
        producer.observe(self.changed(), [], "box-b", now=100)
        self.assertEqual(len(self.fake.actions("definition")), 1)
        self.assertEqual(len(self.fake.actions("complete")), 1)
        self.assertEqual(len(self.fake.actions("publish")), 1)
        self.assertEqual(producer.cache["panelId"], "panel-new")

    def test_immutable_changes_complete_and_publish(self) -> None:
        for field, value in (("title", "new title"), ("taskKey", "new-key"),
                             ("lifecycle", {"mode": "run", "ttlSeconds": 30}),
                             ("sessionId", "new-session")):
            with self.subTest(field=field):
                publisher.save(self.path, {**self.cache, "layout": self.document})
                self.fake.calls.clear()
                changed = {**self.document, field: value}
                with patch.object(publisher, "publication", return_value=changed):
                    publisher.Publisher(self.path).observe(self.task, [], "box-a", now=100)
                self.assertFalse(self.fake.actions("definition"))
                self.assertEqual(len(self.fake.actions("complete")), 1)
                self.assertEqual(len(self.fake.actions("publish")), 1)

    def test_legacy_explicit_session_removal_requires_new_card(self) -> None:
        previous = {**self.document, "sessionId": "old-session"}
        self.fake.document = previous
        publisher.save(self.path, {**self.cache, "definition": publisher.definition(previous)})
        publisher.Publisher(self.path).observe(self.task, [], "box-a", now=100)
        self.assertFalse(self.fake.actions("definition"))
        self.assertEqual(len(self.fake.actions("complete")), 1)
        self.assertEqual(len(self.fake.actions("publish")), 1)
