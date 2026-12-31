import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from review_run import is_original_run, load_replay, replay_history, unavailable_shop_items
from sts2env.protocol import DecisionKind


class ReviewRunTest(unittest.TestCase):
    def test_evaluation_manifest_applies_to_flat_and_experiment_replays(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(json.dumps({"mode": "dread", "game_version": "v0.114.0"}))
            for experiment in ("", "abc"):
                path = root / "replays" / experiment / "run.jsonl.gz"
                path.parent.mkdir(parents=True)
                header = {"steps": 1}
                if experiment:
                    header["experiment_id"] = experiment
                with gzip.open(path, "wt") as stream:
                    print(json.dumps(header), "{}", sep="\n", file=stream)
                self.assertEqual(load_replay(path, {})[0]["game_mode"], "dread")
                with self.assertRaisesRegex(ValueError, "game_version"):
                    load_replay(path, {"game_version": "v0.113.1"})

    def test_legacy_nested_branches_resolve_to_unmodified_evaluation(self):
        root = Path("/runs/original.jsonl.gz").resolve()
        first = Path("/runs/choice-22.jsonl.gz").resolve()
        second = Path("/runs/search-85.jsonl.gz").resolve()
        original = {"win": True, "source": "run_search --replays", "arm": "search:Boss,Elite:0"}
        first_header = {"parent": str(root), "comparison": {
            "baseline": str(root), "step": 22, "label": "#22 地図を取る",
        }}
        second_header = {"parent": str(first), "comparison": {
            "baseline": str(first), "step": 85, "label": "#85 戦闘探索",
        }}
        with patch("review_run.load_replay", side_effect=lambda path, identity: (
            {root: original, first: first_header}[path], []
        )):
            base, history = replay_history(second, second_header, {})
        self.assertEqual(base, root)
        self.assertEqual([item["step"] for item in history], [22, 85])
        self.assertTrue(is_original_run(original))
        self.assertFalse(is_original_run(original | {"arm": "three-elites"}))

    def test_saved_shelf_supplies_unavailable_items_without_frame_extras(self):
        class Names:
            vocab = ["RELIC.STONE_CALENDAR"]

            def __call__(self, key):
                return "暦石"

        row = {"shop": {"g": 109, "full": False, "it": [
            [0, 1, 24, 0, 1, 0, 0],
            [1, 0, 238, 1, 0, 0, 0],
        ]}}
        observation = SimpleNamespace(decision=DecisionKind.SHOP, extra=None)
        self.assertEqual(unavailable_shop_items(Names(), row, observation),
                         ["カード（24G · 売り切れ）", "暦石（238G · あと129G）"])
