"""復盤データを Codex で表示できるリプレイビューアーにまとめる。"""

from base64 import b64encode
from datetime import UTC, datetime
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import UUID, uuid4

import numpy as np
from sts2env import env
from sts2env.protocol import ActionKind
from sts2rl.replay import describe

from review_run import (
    ROOMS, Names, describe_frame, describe_step, is_original_run, load_replay, player_state,
    evaluation_dir, recorded_map, replay_history, request, restore, verify_frame,
)


def pack_step(row, detail, intern, loadouts, gear_indices):
    act, floor = row["g"][:2]
    before = detail["before"]
    gear = [
        [[card["name"], card["count"]] for card in before["deck"]],
        before["relics"], [item["name"] for item in before["potions"]], before["potion_slots"],
    ]
    key = json.dumps(gear, ensure_ascii=False)
    if key not in gear_indices:
        gear_indices[key] = len(loadouts)
        loadouts.append(gear)
    step = {
        "act": act, "floor": floor, "hp": before["hp"], "maxHp": before["max_hp"], "gold": before["gold"],
        "kind": detail["kind"], "selected": detail["selected"] - 1 if detail["selected"] else None,
        "options": [[intern(option["label"]), option["probability"]] for option in detail["options"]],
        "loadout": gear_indices[key],
    }
    if detail["turn"] is not None:
        step.update(turn=detail["turn"], energy=detail["energy"], block=detail["block"])
    if detail["hand"]:
        step["hand"] = [intern(card) for card in detail["hand"]]
    if detail["enemies"]:
        step["enemies"] = [intern(f"{enemy['name']} {enemy['hp']}/{enemy['max_hp']} HP"
                                  + (f"・ブロック{enemy['block']}" if enemy["block"] else "")
                                  + ("（" + "・".join(enemy["intents"]) + "）" if enemy["intents"] else ""))
                           for enemy in detail["enemies"]]
    for field, output in (("changes", "results"), ("unavailable_rewards", "unavailable"),
                          ("skipped_rewards", "skipped"), ("unavailable_shop", "shopUnavailable")):
        if detail.get(field):
            step[output] = [intern(value) for value in detail[field]]
    neighbors = [candidate[1][3] for candidate in row["c"] if candidate[0] == ActionKind.MAP_MOVE]
    if neighbors:
        step["neighbors"] = neighbors
    if detail["selected"] is not None:
        chosen = row["c"][row["a"]]
        if chosen[0] == ActionKind.MAP_MOVE:
            step["destination"] = chosen[1][3]
    return step


def capture_run(process, names, header, rows, intern):
    maps, steps, loadouts = [], [], []
    gear_indices, rooms = {}, {}
    chest = []
    observation = restore(process, header["seed"], (), header["game_mode"])
    before = player_state(process)
    has_pending = header.get("pending") is not None
    for index in range(len(rows) + int(has_pending)):
        pending = index == len(rows)
        row = header["pending"] if pending else rows[index]
        verify_frame(observation, row, index)
        act, floor = row["g"][:2]
        key = f"{act}/{floor}"
        if len(maps) <= act or key not in rooms:
            if observation.in_combat:
                encounter = (observation.extra or {}).get("combat", {}).get("encounter")
                rooms[key] = names("ENCOUNTER." + encounter) if encounter else None
                state = {}
            else:
                state = json.loads(request(process, "state")).get("run", {})
                kind = state.get("room")
                rooms[key] = names.room(kind) if kind and state.get("coord") is not None else None
            if len(maps) <= act:
                layout = recorded_map(process, names, act, ())
                maps.append({
                    "title": layout["title"], "bosses": layout["bosses"], "initialPosition": state.get("coord"),
                    "nodes": [[node["row"], node["col"], node["kind"], node["children"]] for node in layout["nodes"]],
                })
        if pending:
            row = describe(observation, 0, np.zeros(observation.num_actions))
            detail = describe_frame(names, observation, row, before, index)
            detail.update(selected=None, kind="進路（停止中）")
        else:
            detail, observation, before = describe_step(process, names, observation, row, before, index)
        step = pack_step(row, detail, intern, loadouts, gear_indices)
        if chest:
            step["chest"] = chest
        if step.get("destination"):
            chest = []
            if not observation.in_combat and not observation.done:
                state = json.loads(request(process, "state"))
                if state.get("run", {}).get("room") == "Treasure":
                    contents = list(detail["changes"])
                    contents += ["レリック " + names("RELIC." + option[1])
                                 for option in state.get("choices", []) if option[0] == "relic"]
                    chest = [intern(item) for item in contents]
                    step["chest"] = chest
        steps.append(step)
    if not has_pending and (not observation.done or bool(observation.victory) != header["win"]):
        raise ValueError("終局の結果がリプレイと一致しません")
    return {"maps": maps, "steps": steps, "roomsVisited": rooms, "loadouts": loadouts}


def viewer_directory():
    try:
        thread = UUID(os.environ.get("CODEX_THREAD_ID", ""))
    except ValueError:
        return None
    if thread.version != 7:
        return None
    started = datetime.fromtimestamp((thread.int >> 80) / 1000, UTC)
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    directory = codex_home / "visualizations" / started.strftime("%Y/%m/%d") / str(thread)
    return directory if directory.is_dir() else None


def viewer_output(requested):
    directory = viewer_directory()
    if requested is None:
        if directory is None:
            raise ValueError("Codex タスクの視覚化ディレクトリが見つかりません。--out で指定してください")
        requested = directory / f"alphadefect-replay-{uuid4().hex[:12]}.html"
    if directory and requested.resolve().parent != directory.resolve():
        raise ValueError(f"チャット内表示の --out は、このタスクの視覚化ディレクトリを指定してください: {directory}")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.html", requested.name) or requested.exists():
        raise ValueError("--out には英小文字・数字・ハイフンで、新しい .html ファイル名を指定してください")
    return requested


def replay_viewer(args, source, game, dll, dotnet, identity):
    output_path = viewer_output(args.out)
    names = Names(game / "res/localization" / args.language, source / "engine/catalog")
    env.DOTNET = dotnet
    words, runs = {}, []

    def intern(label):
        return words.setdefault(label, len(words))

    if args.compare:
        if len(args.replays) != 1:
            raise ValueError("--compare には比較したい分岐のリプレイを1本指定してください")
        header, rows = load_replay(args.replays[0], identity)
        if not header.get("parent"):
            raise ValueError("元のランが記録された分岐のリプレイを指定してください")
        path, history = replay_history(args.replays[0], header, identity)
        baseline, baseline_rows = load_replay(path, identity)
        if any(baseline[key] != header[key] for key in ("seed", "version", "game_mode")):
            raise ValueError("元のランと分岐の seed・重み・ゲームモードが一致しません")
        baseline_name = baseline.get("arm") or path.name.removesuffix(".jsonl.gz")
        baseline_label = "元のラン" if is_original_run(baseline) else f"比較起点 · {baseline_name}"
        branch_label = " / ".join(item["label"] for item in history)
        if not branch_label:
            branch_label = header.get("comparison", {}).get("label") or args.replays[0].name.removesuffix(".jsonl.gz")
        records = ((baseline, baseline_rows, baseline_label), (header, rows, branch_label))
    else:
        def recordings():
            for path in args.replays:
                header, rows = load_replay(path, identity)
                label = header.get("comparison", {}).get("label")
                if not label:
                    directory = evaluation_dir(path, header)
                    label = directory.name if directory else path.name.removesuffix(".jsonl.gz")
                yield header, rows, label

        records = recordings()
    with tempfile.TemporaryFile() as log:
        process = env._Process(dll, log)
        try:
            for header, rows, label in records:
                run = capture_run(process, names, header, rows, intern)
                outcome = "停止中" if header["win"] is None else "勝利" if header["win"] else "敗北"
                run.update(seed=header["seed"], checkpoint=header["version"], gameMode=header["game_mode"], routeLabel=label,
                           lastFloor=header["floor"], outcome=outcome, recordedSteps=len(rows),
                           startAt=args.at - 1 if not runs else 0)
                if not 0 <= run["startAt"] < len(run["steps"]):
                    raise ValueError(f"--at は 1–{len(run['steps'])} の判断番号を指定してください")
                runs.append(run)
        except env.EngineError as error:
            raise ValueError(f"AlphaDefect が復元に失敗しました: {error}") from error
        finally:
            process.close()
    payload = {
        "gameVersion": args.version, "runs": runs, "words": list(words),
        "roomNames": {kind: names.room(kind) for kind in ROOMS},
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    html = template.replace("__ALPHADEFECT_VIEWER_DATA__", data)
    if len(html.encode()) >= 1_000_000:
        packed = b64encode(gzip.compress(data.encode())).decode("ascii")
        html = template.replace("__ALPHADEFECT_VIEWER_DATA__", json.dumps({"gzip": packed}))
        if len(html.encode()) >= 1_000_000:
            raise ValueError("圧縮後も Lab のチャット表示上限（1 MB）を超えました。比較するリプレイを減らしてください")
    with output_path.open("x", encoding="utf-8") as output:
        output.write(html)
    print("visualize" + json.dumps({"path": str(output_path.resolve())}, ensure_ascii=False, separators=(",", ":")) + "")
