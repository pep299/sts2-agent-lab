"""Replay recorded decisions against AlphaDefect and evaluate alternative continuations."""

from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys


class ReplayMismatch(ValueError):
    def __init__(self, reason, recorded, replayed):
        super().__init__(reason)
        self.details = {"reason": reason, "recorded": recorded, "replayed": replayed}


def read_recording(path):
    log = path / "decisions.jsonl" if path.is_dir() else path
    data = log.read_bytes()
    if not data or not data.endswith(b"\n"):
        raise ValueError("記録の末尾が未確定です。書き込みが終わってから読み直してください")
    rows = [json.loads(line) for line in data.splitlines()]
    header = rows.pop(0)
    if header.get("kind") != "run" or header.get("schema") != 1:
        raise ValueError("認識できるラン記録のヘッダーがありません")
    if not rows:
        raise ValueError("決定が記録されていません")
    return log, hashlib.sha256(data).hexdigest(), header, rows


def read_json(engine, operation):
    engine.send({"op": operation})
    return json.loads(engine.recv())


def card_state(card, in_hand=False):
    return {
        "id": card["id"], "up": card["up"], "ench": card.get("ench"),
        "replay": card.get("replay", 0), "cost": card.get("cost") if in_hand else None,
    }


def recorded_state(engine, probe, frame):
    if probe["in_combat"]:
        run = read_json(engine, "runinfo")
        player = probe["player"]
        deck = run["deck"]
        coord = None
        combat = {
            "turn": probe["player_turn"], "energy": player["energy"], "block": player["block"],
            "stars": player["stars"], "powers": player["powers"],
            "hand": [card_state(card, in_hand=True) for card in probe["hand"]],
            "discard": [card_state(card) for card in probe["discard"]],
            "exhaust": [card_state(card) for card in probe["exhaust"]],
            "drawCount": len(probe["draw"]),
            "enemies": [
                {key: enemy.get(key) for key in ("id", "hp", "block", "alive", "powers", "move")}
                | {"maxHp": enemy["max_hp"]}
                for enemy in probe["enemies"]
            ],
        }
    else:
        player = run = probe["run"]
        deck = [card_state(card) for card in run["deck"]]
        coord = run["coord"]
        combat = None
    return {
        "act": int(frame.act), "floor": int(frame.floor), "coord": coord,
        "hp": player["hp"], "maxHp": player["max_hp"], "gold": player["gold"],
        "deck": deck, "relics": player["relics"], "potions": player["potions"], "combat": combat,
    }


def check_state(recorded, replayed):
    expected = recorded.copy()
    if replayed["combat"] is not None:
        expected["coord"] = None
        expected["deck"] = [card["id"] + ("+" if card["up"] else "") for card in expected["deck"]]
    for field, value in expected.items():
        if value != replayed[field]:
            raise ReplayMismatch(f"state.{field}", value, replayed[field])


def action_multiset(actions):
    return Counter(json.dumps(action, separators=(",", ":")) for action in actions)


def match_action(row, probe):
    choices = probe.get("choices", [])
    phase = row["phase"]
    if phase != probe["decision"] and phase != "RunPotion":
        raise ReplayMismatch("decision phase", phase, probe["decision"])
    picked = row["action"]
    candidates = row["candidates"]
    if candidates is not None:
        comparable = {
            "Map": {"map"}, "Event": {"event"}, "Combat": {"play", "potion", "end_turn"},
            "Rewards": {"reward", "leave"},
        }.get(phase)
        offered = choices if comparable is None else [choice for choice in choices if choice[0] in comparable]
        if action_multiset(candidates) != action_multiset(offered):
            raise ReplayMismatch("legal actions", candidates, offered)
    indices = [index for index, choice in enumerate(choices) if choice == picked]
    if len(indices) != 1:
        raise ReplayMismatch("chosen action missing or ambiguous", picked, choices)
    return indices[0]


def match_selection(row, probe):
    choices = probe.get("choices", [])
    if probe["decision"] != "CardSelect":
        raise ReplayMismatch("decision phase", "CardSelect", probe["decision"])
    if row["candidates"] is not None:
        offered = [choice[:3] for choice in choices if choice[0] == "select"]
        if action_multiset(row["candidates"]) != action_multiset(offered):
            raise ReplayMismatch("selection offers", row["candidates"], offered)
    selected = []
    for card_id, upgrades, occurrence, pool_count in row["action"][1]:
        matching = [choice for choice in choices if choice[:3] == ["select", card_id, upgrades]]
        if len(matching) != 1:
            matching = ([choice for choice in matching if choice[3] == occurrence]
                        if len(matching) == pool_count else [])
        if len(matching) != 1 or matching[0] in selected:
            raise ReplayMismatch("selected card missing or ambiguous", [card_id, upgrades, occurrence], choices)
        selected.append(matching[0])
    if not selected:
        selected.append(["confirm"] if ["confirm"] in choices else ["cancel"])
    if selected[0] not in choices:
        raise ReplayMismatch("selection could not be submitted", selected, choices)
    return selected


def selection_count(frame):
    from sts2env.protocol import TokenKind

    prompts = frame.tok_feats[frame.tok_ints[:, 0] == TokenKind.SELECT_PROMPT]
    return int(prompts[0, 9]) if len(prompts) == 1 else None


def play_selection(engine, parse, frame, choices, selection):
    for index, action in enumerate(selection):
        if action not in choices:
            raise ReplayMismatch("selected card disappeared", action, choices)
        frame = observation(engine, parse, {"op": "step", "action": choices.index(action)})
        if index + 1 < len(selection):
            if selection_count(frame) != index + 1:
                raise ReplayMismatch("selection ended before all recorded picks", selection, action)
            choices = read_json(engine, "state")["choices"]
    if selection[-1][0] == "select" and selection_count(frame) == len(selection):
        choices = read_json(engine, "state")["choices"]
        if ["confirm"] not in choices:
            raise ReplayMismatch("selection cannot be confirmed", ["confirm"], choices)
        frame = observation(engine, parse, {"op": "step", "action": choices.index(["confirm"])})
    return frame


def observation(engine, parse, request):
    engine.send(request)
    return parse(engine.recv())


def rollout(engine, parse, policy, frame, choices, initial, scope, limit):
    actions = []
    for _ in range(limit):
        action = initial if not actions else int(policy(frame).argmax())
        actions.append({"act": frame.act + 1, "floor": frame.floor, "hp": frame.hp, "action": choices[action]})
        frame = observation(engine, parse, {"op": "step", "action": action})
        if frame.done or frame.stuck or not frame.num_actions or (scope == "fight" and not frame.in_combat):
            break
        choices = read_json(engine, "state")["choices"]
    hp = frame.hp
    if frame.stuck or (not frame.done and not frame.num_actions):
        status = "stuck"
    elif frame.done:
        terminal = read_json(engine, "state")
        status = "victory" if terminal["won"] else "death"
        state = terminal["player"] if terminal["in_combat"] else terminal["run"]
        hp = state["hp"]
        if status == "victory" and hp == 0:
            hp = None
    elif scope == "fight" and not frame.in_combat:
        status = "fight_finished"
    else:
        status = "step_limit"
    return {"status": status, "act": frame.act + 1, "floor": frame.floor, "hp": hp, "actions": actions}


def fork(engine, parse, policy, frame, probe, actual, prediction, args):
    if args.scope == "fight" and not frame.in_combat:
        raise ValueError("--scope fight では戦闘中の決定を指定してください")
    read_snapshot = {"op": "snapshot", "slot": 0}
    engine.send(read_snapshot)
    engine.recv()
    arms = {}
    for name, index in (("human_first", actual), ("alphadefect_first", prediction)):
        arms[name] = rollout(engine, parse, policy, frame, probe["choices"], index, args.scope, args.max_steps)
        frame = observation(engine, parse, {"op": "restore", "slot": 0})
        restored = read_json(engine, "state")
        if probe != restored:
            raise ReplayMismatch("fork root state after restore", probe, restored)
    engine.send({"op": "drop", "slot": 0})
    engine.recv()
    return arms, frame


def compare(engine, parse, policy, header, rows, args, report):
    frame = observation(engine, parse, {
        "op": "reset", "mode": "run", "game_mode": "standard",
        "seed": header["seed"], "character": header["character"], "ascension": header["ascension"],
        "route_summary": True, "labels": True, "auto_gold": False, "auto_relics": False,
    })
    for row in rows:
        kind = row["kind"]
        sequence = len(report["decisions"])
        if kind in {"save", "ui"}:
            continue
        if kind == "gap":
            raise ReplayMismatch("recorder gap", row, None)
        if kind == "terminal":
            probe = read_json(engine, "state")
            if not frame.done or row["victory"] != probe["won"] or row["state"]["hp"] != frame.hp:
                raise ReplayMismatch("terminal outcome", [row["victory"], row["state"]["hp"]], [probe["won"], frame.hp])
            report["terminal"] = {"victory": probe["won"], "floor": frame.floor, "hp": frame.hp}
            return
        if kind != "decision" or row["sequence"] != sequence + 1:
            raise ReplayMismatch("recording order", row, sequence + 1)
        if frame.stuck or frame.done or not frame.num_actions:
            raise ReplayMismatch("AlphaDefect reached a boundary before the recorded action", row["phase"], frame.decision.name)
        probe = read_json(engine, "state")
        check_state(row["state"], recorded_state(engine, probe, frame))
        if row.get("map") is not None:
            map_nodes = read_json(engine, "runinfo")["map"]
            if row["map"] != map_nodes:
                raise ReplayMismatch("visible map", row["map"], map_nodes)
        selection = match_selection(row, probe) if row["phase"] == "CardSelect" else None
        choices = probe["choices"]
        actual = choices.index(selection[0]) if selection is not None else match_action(row, probe)
        probabilities = policy(frame)
        prediction = int(probabilities.argmax())
        result = {
            "sequence": row["sequence"], "act": frame.act + 1, "floor": frame.floor,
            "turn": probe.get("player_turn"), "phase": probe["decision"], "hp": frame.hp,
            "human": choices[actual], "alphadefect": choices[prediction],
            "human_label": frame.labels[actual], "alphadefect_label": frame.labels[prediction],
            "human_probability": float(probabilities[actual]), "alphadefect_probability": float(probabilities[prediction]),
            "differs": choices[actual] != choices[prediction],
        }
        if selection is not None:
            result["human_selection"] = selection
        if (args.at == row["sequence"] or
                args.first_difference and result["differs"] and (args.scope != "fight" or frame.in_combat)
                and "branch" not in report):
            arms, frame = fork(engine, parse, policy, frame, probe, actual, prediction, args)
            report["branch"] = {"root": result, "scope": args.scope, **arms}
        if selection is None:
            frame = observation(engine, parse, {"op": "step", "action": actual})
        else:
            frame = play_selection(engine, parse, frame, choices, selection)
        report["decisions"].append(result)


@contextmanager
def session(source, host, weights, engine_log, unlocks):
    sys.path.insert(0, str(source / "tools"))
    sys.path.insert(0, str(source / "python"))
    from ability_test import load_net
    from sim_pimc import MODE_RUN, make_evaluator
    from sts2env.env import _Process
    from sts2env.protocol import parse
    import torch

    torch.set_num_threads(1)
    network, checkpoint = load_net(str(weights))
    evaluator = make_evaluator(None, network, "cpu", policy_mode=MODE_RUN, strip_priv=True)
    with engine_log.open("wb") as log:
        key = "STS2_REPLAY_UNLOCKS"
        previous = os.environ.get(key)
        os.environ[key] = json.dumps(unlocks, separators=(",", ":"))
        try:
            engine = _Process(host, log)
        finally:
            if previous is None:
                os.environ.pop(key)
            else:
                os.environ[key] = previous
        try:
            yield engine, parse, evaluator.policy, checkpoint.get("version")
        finally:
            engine.close()


def compare_human(args, source, host, weights, identity):
    path, digest, header, rows = read_recording(args.recording)
    if (header["gameVersion"], header["gameSha256"]) != (identity["game_version"], identity["game_sha256"]):
        raise ValueError("記録と AlphaDefect ホストのゲームビルドが一致しません")
    if header["character"] != "FOOL" or header["mode"] != "Standard" or header["custom"] or header["modifiers"]:
        raise ValueError("比較対象は Fool の単独・通常ランです")
    if header["resumed"]:
        raise ValueError("開始時の行動が必要です。新規開始の記録を指定してください")
    if (args.at is not None and args.at < 1) or args.max_steps < 1:
        raise ValueError("--at と --max-steps には正の整数を指定してください")
    args.output.mkdir(parents=True, exist_ok=False)
    report = {
        "source": str(path.resolve()), "recording_sha256": digest, "run": header,
        "engine": identity, "policy": "greedy", "decisions": [],
    }
    try:
        with session(source, host, weights, args.output / "engine.log", header["unlock"]) as (engine, parse, policy, version):
            report["policy_version"] = version
            compare(engine, parse, policy, header, rows, args, report)
        report["status"] = "complete" if "terminal" in report else "recorded_prefix"
        if (args.at is not None or args.first_difference) and "branch" not in report:
            report["status"] = "branch_point_missing"
        elif "branch" in report and any(
                report["branch"][arm]["status"] in {"stuck", "step_limit"}
                for arm in ("human_first", "alphadefect_first")):
            report["status"] = "branch_incomplete"
    except ReplayMismatch as error:
        report["status"] = "mismatch"
        report["mismatch"] = {"after_verified": len(report["decisions"]), **error.details}
    except Exception as error:
        report["status"] = "error"
        report["error"] = str(error)
        raise
    finally:
        report["matches"] = len(report["decisions"])
        report["disagreements"] = sum(row["differs"] for row in report["decisions"])
        result = args.output / "report.json"
        result.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(f'{result} ({report["status"]}, {report["matches"]} 件照合, {report["disagreements"]} 件判断差)')
    return report["status"] in {"complete", "recorded_prefix"}
