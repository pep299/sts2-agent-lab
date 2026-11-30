"""AlphaDefect の方策で1マス進めて、復元できる行動列を保存する。"""

from contextlib import redirect_stdout
import gzip
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

import numpy as np
import run_search
from sts2env import env
from sts2env.protocol import ActionKind, DecisionKind
from sts2rl.replay import describe

from review_run import (
    Names, describe_step, frame_signature, load_replay, option_labels, player_state,
    print_options, print_text, recorded_map, resources, restore, verify_frame, write_map,
)


def resume_point(args, identity):
    if args.replay is None:
        if args.at is not None or not args.seed.strip():
            raise ValueError("新規ランは空でない --seed を指定してください。--at はリプレイの復元に使います")
        return args.seed, None, [], None
    header, rows = load_replay(args.replay, identity)
    offset = len(rows) if args.at is None else args.at - 1
    if 0 <= offset < len(rows):
        frame = rows[offset]
    elif offset == len(rows) and header.get("pending") is not None:
        frame = header["pending"]
    elif args.at is None:
        raise ValueError("このリプレイは停止中のランではありません。--at で進路判断の番号を指定してください")
    else:
        raise ValueError(f"リプレイに判断 #{args.at} がありません")
    if frame["d"] != DecisionKind.MAP:
        raise ValueError(f"判断 #{offset + 1} は進路選択ではありません")
    return header["seed"], header["version"], rows[:offset], frame


def policy_row(runner, observation, target):
    count = observation.num_actions
    logits, _ = runner.ev.forward([observation], [run_search.MODE_RUN])
    p = runner.torch.softmax(logits[0, :count].double(), -1).numpy()
    row = describe(observation, int(np.argmax(p)), p)
    if target is not None:
        row["a"] = route_action(row, target)
    return row


def route_action(row, target):
    routes = {tuple(candidate[1][3]): i for i, candidate in enumerate(row["c"])
              if candidate[0] == ActionKind.MAP_MOVE}
    if target not in routes:
        allowed = "／".join(f"{r},{c}" for r, c in routes) or "なし"
        raise ValueError(f"行{target[0]}・列{target[1]}には進めません。移動候補 {allowed}")
    return routes[target]


def play_room(runner, names, seed, rows, initial, target):
    process = runner.real
    observation = restore(process, seed, rows)
    if initial is not None:
        verify_frame(observation, initial, len(rows))
    before = player_state(process)
    movement = None
    details = []
    for completed in range(runner.a.cap + 1):
        if observation.stuck or (not observation.done and observation.num_actions == 0):
            raise ValueError(f"Act {observation.act + 1} の {observation.floor}階で進行不能になりました")
        if observation.done or (movement is not None and observation.decision == DecisionKind.MAP):
            break
        if completed == runner.a.cap:
            raise ValueError(f"1マスの進行が {runner.a.cap} 判断の上限に達しました")
        next_target = target if observation.decision == DecisionKind.MAP and movement is None else None
        row = policy_row(runner, observation, next_target)
        selected = row["c"][row["a"]]
        detail, observation, before = describe_step(process, names, observation, row, before, len(rows))
        rows.append(row)
        if selected[0] == ActionKind.MAP_MOVE:
            movement = {"destination": selected[1][3], **detail}
            room_floor = int(observation.floor)
            room_map = recorded_map(process, names, int(observation.act), rows)
        elif movement is not None:
            details.append(detail)
    if movement is None:
        raise ValueError("最初のマスへ移動する前にランが終了しました")
    pending = None
    next_stop = None
    if not observation.done:
        next_row = policy_row(runner, observation, None)
        pending = frame_signature(next_row)
        next_stop = {
            "step": len(rows) + 1, "act": int(observation.act) + 1, "floor": int(observation.floor),
            "before": resources(names, before), "options": option_labels(names, next_row, observation),
        }
        if next_stop["act"] != room_map["act"]:
            next_stop["map"] = recorded_map(process, names, int(observation.act), rows)
    return observation, movement, room_floor, room_map, details, pending, next_stop


def save_replay(path, header, rows):
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "replay.jsonl.gz"
        with gzip.open(staged, "wt", encoding="utf-8") as output:
            for item in (header, *rows):
                output.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.link(staged, path)


def print_advance(report, args):
    print(f"保存 {report['replay']}")
    move = report["movement"]
    row, col = move["destination"]
    print(f"移動 #{move['step']} → 行{row}・列{col}")
    print_options(move["options"], move["selected"])
    room = report["room"]
    stop = report["next"]
    new_act = (stop or {}).get("map")
    replay = shlex.quote(report["replay"])
    continuation = (f"review {replay} --act {room['map']['act']} --floor {room['floor']} "
                    f"--page-size {args.page_size} --language {args.language} --page 2")
    print()
    print_text(room, None if new_act else args.map, continuation)
    if stop is None:
        print("\n終局 " + ("勝利" if room["win"] else "敗北"))
    else:
        before = stop["before"]
        print(f"\n停止 #{stop['step']} · Act {stop['act']} · {stop['floor']}階 · "
              f"HP {before['hp']}/{before['max_hp']} · {before['gold']}G")
        if new_act:
            print(f"Act {new_act['act']} {new_act['title']} · " + " → ".join(new_act["bosses"]))
            if args.map:
                print(f"マップ {args.map.resolve()}")
        print_options(stop["options"])


def advance_run(args, source, game, dll, dotnet, weights, identity):
    if args.out.exists() or (args.map and args.map.resolve() == args.out.resolve()):
        raise ValueError("--out には新しいリプレイファイルを指定してください")
    for destination in (args.out, args.map):
        if destination and not destination.parent.is_dir():
            raise ValueError(f"保存先のディレクトリが見つかりません: {destination.parent}")
    if args.map and args.map.exists():
        raise ValueError("--map には新しいファイルを指定してください")
    seed, checkpoint, rows, initial = resume_point(args, identity)
    names = Names(game / "res/localization" / args.language, source / "engine/catalog")
    env.DOTNET = dotnet
    with tempfile.TemporaryDirectory() as scratch:
        settings = run_search.parse(["--seeds", "", "--out", scratch, "--ckpt", str(weights), "--dll", str(dll),
                                     "--device", "cpu", "--procs", "1", "--sims", "0"])
        settings.k_shard = 0
        settings.no_search = True
        with redirect_stdout(sys.stderr):
            runner = run_search.boss_pimc.Runner(settings)
        try:
            runner.torch.set_num_threads(1)
            if checkpoint is not None and checkpoint != runner.version:
                raise ValueError(f"リプレイの重み v{checkpoint} が実行する重み v{runner.version} と一致しません")
            stop, movement, floor, layout, details, pending, next_stop = play_room(
                runner, names, seed, rows, initial, args.to)
        except env.EngineError as error:
            raise ValueError(f"AlphaDefect が進行に失敗しました: {error}") from error
        finally:
            runner.close()
    won = stop.victory if stop.done else None
    header = {
        "seed": seed, "version": runner.version, "identity": identity, "steps": len(rows),
        "floor": int(stop.floor), "act": int(stop.act), "win": won, "pending": pending,
        "source": "lab advance", "parent": str(args.replay.resolve()) if args.replay else None,
    }
    save_replay(args.out, header, rows)
    if args.map:
        write_map(args.map, (next_stop or {}).get("map", layout))
    room = {
        "seed": seed, "checkpoint": runner.version, "game_version": args.version,
        "win": won, "last_floor": int(stop.floor), "floor": floor, "map": layout,
        "page": 1, "pages": max(1, (len(details) + args.page_size - 1) // args.page_size),
        "arrival": movement["changes"], "decisions": details[:args.page_size],
    }
    report = {"replay": str(args.out.resolve()), "movement": movement, "room": room, "next": next_stop}
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False))
    else:
        print_advance(report, args)
