"""同じリプレイの指定判断から方策を分岐し、復盤できる形で保存する。"""

from collections import deque
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import zlib

import numpy as np
from sts2env import env
from sts2env.protocol import DecisionKind
from sts2rl.replay import describe

from replay_viewer import replay_viewer
from review_run import (
    Names, describe_frame, frame_signature, is_original_run, load_replay, option_labels, player_state,
    recorded_map, replay_history, request, reset_options, resources, restore, reward_options, verify_frame,
)


def branch_position(args, identity):
    header, rows = load_replay(args.replay, identity)
    offset = args.at - 1 if args.at is not None else len(rows)
    pending = header.get("pending") if offset == len(rows) else None
    if pending is not None:
        frame = pending
    elif 0 <= offset < len(rows):
        frame = rows[offset]
    elif args.at is None:
        raise ValueError("完走済みのリプレイは --at で判断番号を指定してください")
    else:
        raise ValueError(f"リプレイに判断 #{args.at} がありません")
    return header, rows[:offset], frame


def inspect_branch(args, source, game, dll, dotnet, identity):
    header, rows, frame = branch_position(args, identity)
    env.DOTNET = dotnet
    names = Names(game / "res/localization" / args.language, source / "engine/catalog")
    with tempfile.TemporaryFile() as log:
        process = env._Process(dll, log)
        try:
            observation = restore(process, header["seed"], rows, header["game_mode"])
            verify_frame(observation, frame, len(rows))
            before = player_state(process)
            row = frame if "a" in frame else describe(observation, 0, np.zeros(observation.num_actions))
            detail = describe_frame(names, observation, row, before, len(rows))
            if observation.decision == DecisionKind.REWARDS:
                reward_options(process, names, observation, detail["options"], row["a"], before)
            if "a" not in frame:
                detail["selected"] = None
            for number, option in enumerate(detail["options"], 1):
                option["number"] = number
            detail.update(act=int(observation.act) + 1, floor=int(observation.floor),
                          in_combat=bool(observation.in_combat), game_mode=header["game_mode"])
            if observation.decision == DecisionKind.MAP:
                detail["map"] = recorded_map(process, names, int(observation.act), rows)
        except env.EngineError as error:
            raise ValueError(f"AlphaDefect が復元に失敗しました: {error}") from error
        finally:
            process.close()
    print(json.dumps(detail, ensure_ascii=False))


def search_context(process, observation):
    encounter = (observation.extra or {}).get("combat", {})
    act, floor = int(observation.act), int(observation.floor)
    if act == 2 and not encounter:
        raise ValueError("Act 3 の探索は戦闘の最初の判断を --at に指定してください")
    first_boss = False
    if act == 2 and encounter.get("room") == "Boss":
        first_boss = encounter["encounter"] == json.loads(request(process, "runinfo"))["acts"][act]["boss"]
    return {"boss3_first": first_boss, "floor0": floor}, (act == 2 and encounter.get("room") == "Boss" and not first_boss)


def play_branch(args, runner, names, header, rows, frame, settings, mode_run):
    from advance_run import route_action

    process = runner.real
    seed, game_mode = header["seed"], header["game_mode"]
    observation = restore(process, seed, rows, game_mode)
    start = len(rows)
    verify_frame(observation, frame, start)
    if args.route and observation.decision != DecisionKind.MAP:
        raise ValueError("--route の開始判断は進路選択を指定してください")
    if args.choice is not None and not 1 <= args.choice <= observation.num_actions:
        raise ValueError(f"判断 #{start + 1} の候補は 1–{observation.num_actions} です")
    searching = args.search is not None
    if searching:
        if not observation.in_combat:
            raise ValueError("--search の開始判断は戦闘を指定してください")
        runner.ctx, first_boss_cleared = search_context(process, observation)
        reward = runner.rw
        runner.ms_root = (reward["floor_reward"] * int(observation.floor)
                          + reward["act1_boss_reward"] * (observation.act >= 1)
                          + reward["act2_boss_reward"] * (observation.act >= 2)
                          + reward["act3_boss_reward"] * first_boss_cleared)
        runner.cur_key = ("run", seed)
        runner.acc = {}
    base = dict(op="reset", **reset_options(seed, game_mode), labels=False)
    history = [row["a"] for row in rows]
    route = deque(args.route or ())
    start_act = observation.act
    changes = []
    search_count = 0
    fight = {"hp_before": int(observation.hp)} if searching else None
    for _ in range(settings.cap):
        if observation.stuck or (not observation.done and not observation.num_actions):
            raise ValueError(f"{observation.floor}階で進行不能になりました")
        at_map = observation.decision == DecisionKind.MAP
        if observation.done or (args.until == "next-route" and at_map and len(rows) > start and not route):
            break
        logits, _ = runner.ev.forward([observation], [mode_run])
        probabilities = runner.torch.softmax(logits[0, :observation.num_actions].double(), -1).numpy()
        greedy = int(np.argmax(probabilities))
        row = describe(observation, greedy, probabilities)
        action = greedy
        route_override = bool(route and at_map)
        action_override = len(rows) == start and args.choice is not None
        if route_override:
            if observation.act != start_act:
                raise ValueError("--route は同じ Act 内の連続した座標を指定してください")
            action = route_action(row, route.popleft())
        elif action_override:
            action = args.choice - 1
        elif searching and runner.gated(probabilities):
            search_seed = zlib.crc32(f"{seed}:{len(rows)}:{settings.policy_seed}".encode()) & 0x3FFFFFFF
            result = runner.search(base, history, observation, probabilities, search_seed)
            action = int(result["best"])
            search_count += 1
        if action != greedy or route_override or action_override:
            options = option_labels(names, row, observation)
            changes.append({"step": len(rows) + 1, "number": action + 1, "selected": options[action]["label"]})
        row["a"] = action
        rows.append(row)
        history.append(action)
        previous_hp = int(observation.hp)
        observation = env.parse(request(process, "step", action=action))
        if searching and (observation.done or not observation.in_combat or int(observation.floor) != runner.ctx["floor0"]):
            if observation.done and observation.victory and not observation.hp:
                fight["last_decision_hp"] = previous_hp
            else:
                fight["hp_after"] = int(observation.hp)
            searching = False
    else:
        raise ValueError(f"分岐後 {settings.cap} 判断の上限に達しました")
    if route:
        raise ValueError("指定したルートの途中でランが終わりました")
    return observation, changes, search_count, fight


def branch_run(args, source, game, dll, dotnet, weights, identity, output_root):
    import run_search
    from advance_run import save_replay

    header, rows, frame = branch_position(args, identity)
    start = len(rows) + 1
    if args.search is not None and args.search < 1:
        raise ValueError("--search は正の探索予算を指定してください")
    baseline, history = replay_history(args.replay, header, identity)
    parent = args.replay.resolve()
    baseline_header = header if baseline == parent else load_replay(baseline, identity)[0]
    names = Names(game / "res/localization" / args.language, source / "engine/catalog")
    env.DOTNET = dotnet
    with tempfile.TemporaryDirectory() as scratch:
        settings = run_search.parse(["--seeds", "", "--out", scratch, "--ckpt", str(weights), "--dll", str(dll),
                                     "--device", "cpu", "--procs", "4" if args.search else "1",
                                     "--sims", str(args.search or 0), "--tau", "1"])
        settings.k_shard = 0
        settings.no_search = not args.search
        with redirect_stdout(sys.stderr):
            runner_type = run_search.RunTreeRunner if args.search else run_search.boss_pimc.Runner
            runner = runner_type(settings)
        try:
            runner.torch.set_num_threads(1)
            if header["version"] != runner.version:
                raise ValueError(f"リプレイの重み v{header['version']} が実行する重み v{runner.version} と一致しません")
            observation, changes, searches, fight = play_branch(
                args, runner, names, header, rows, frame, settings, run_search.MODE_RUN)
            if observation.done:
                pending = None
            else:
                pending = frame_signature(describe(observation, 0, np.zeros(observation.num_actions)))
            end = resources(names, player_state(runner.real)) if pending else None
        except env.EngineError as error:
            raise ValueError(f"AlphaDefect が分岐できませんでした: {error}") from error
        finally:
            runner.close()
    output_root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="branch-", dir=output_root))
    mode = "route" if args.route else "choice" if args.choice else "search" if args.search else "next"
    replay = directory / f"{mode}-{start}.jsonl.gz"
    history = [
        item if item.get("through", item["step"]) < start else
        item | {"through": start - 1, "label": item["label"] + "（途中まで）"}
        for item in history if item["step"] < start
    ]
    if not args.next:
        detail = (args.label or "").strip()
        if not detail:
            if args.choice is not None:
                detail = changes[0]["selected"]
            elif args.route:
                detail = f"指定ルート（{len(args.route)}マス）"
            elif args.search:
                detail = f"戦闘探索（{args.search}）"
        history.append({"step": start, "through": max((change["step"] for change in changes), default=start),
                        "label": f"#{start} {detail}"})
    label = " / ".join(item["label"] for item in history) or "AlphaDefectで続行"
    comparison = {"baseline": str(baseline), "interventions": history, "label": label}
    saved = {"seed": header["seed"], "game_mode": header["game_mode"], "version": header["version"],
             "identity": identity, "steps": len(rows),
             "floor": int(observation.floor), "act": int(observation.act),
             "win": bool(observation.victory) if observation.done else None,
             "pending": pending, "parent": str(parent), "source": "lab branch", "comparison": comparison}
    save_replay(replay, saved, rows)
    report = {"replay": str(replay.resolve()), "parent": str(parent), "start": start, "choices": changes,
              "game_mode": saved["game_mode"],
              "win": saved["win"], "act": saved["act"] + 1, "floor": saved["floor"],
              "next": len(rows) + 1 if pending else None, "label": label}
    if is_original_run(baseline_header):
        report["original_replay"] = str(baseline)
    if end is not None:
        report.update(hp=end["hp"], max_hp=end["max_hp"], gold=end["gold"])
    if args.search:
        report.update(search_budget=args.search, searches=searches, fight=fight)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if args.show:
        viewer_args = SimpleNamespace(
            out=None, replays=(replay,), compare=True, version=args.version, language=args.language, at=1)
        replay_viewer(viewer_args, source, game, dll, dotnet, identity)
