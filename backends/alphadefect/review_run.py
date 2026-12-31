"""AlphaDefect の観測とゲーム資産から、リプレイの指定範囲を復盤する。"""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import gzip
import json
from pathlib import Path
import re
import tempfile

import numpy as np
from sts2env import env
from sts2env.protocol import ActionKind, DecisionKind, TokenKind, Zone
from sts2rl.replay import describe as describe_observation


ROOMS = {
    "Ancient": ("古", "ANCIENT"), "Monster": ("戦", "ENEMY"), "Unknown": ("？", "UNKNOWN"),
    "Elite": ("精", "ELITE"), "Shop": ("店", "MERCHANT"), "Treasure": ("宝", "TREASURE"),
    "RestSite": ("休", "REST"), "Boss": ("ボ", "BOSS"), "Unassigned": ("始", "MAP"),
}
DECISIONS = (
    "停止", "戦闘", "カード選択", "カード報酬", "パック選択", "報酬",
    "イベント", "休憩所", "ショップ", "宝箱", "占い", "進路", "終了",
)
INTENTS = ("攻撃", "強化", "妨害", "防御", "回復／召喚", "停止／離脱", "その他")
REWARDS = {
    "CardReward": "カード報酬", "GoldReward": "ゴールド", "RelicReward": "レリック報酬",
    "PotionReward": "ポーション報酬", "CardRemovalReward": "カード削除", "CardUpgradeReward": "カード強化",
}


class Names:
    TABLES = {
        "CARD": "cards", "MONSTER": "monsters", "RELIC": "relics", "POTION": "potions",
        "ACT": "acts", "ENCOUNTER": "encounters", "ENCHANTMENT": "enchantments",
    }

    def __init__(self, localization, catalog):
        if not (localization / "cards.json").is_file():
            raise ValueError(f"ゲーム版の表示データが見つかりません: {localization}")
        self.tables = {path.stem: json.loads(path.read_text(encoding="utf-8"))
                       for path in localization.glob("*.json")}
        self.vocab = (catalog / "vocab.txt").read_text(encoding="utf-8").splitlines()
        self.aliases = defaultdict(list)
        aliases = catalog / "aliases.txt"
        if aliases.is_file():
            for line in aliases.read_text(encoding="utf-8").splitlines():
                pair = line.partition("#")[0].split()
                if pair:
                    canonical, old = pair
                    self.aliases[old].append(canonical)

    def room(self, kind):
        entry = ROOMS.get(kind, ("", kind))[1]
        return self.tables.get("map", {}).get(f"LEGEND_{entry}.title", kind)

    def __call__(self, key):
        if isinstance(key, int):
            key = self.vocab[key] if 0 <= key < len(self.vocab) else str(key)
        prefix, sep, entry = key.partition(":")
        result = key
        if sep and prefix == "EVENTOPT":
            result = next((self.tables.get(table, {}).get(entry + ".title")
                           for table in ("events", "ancients")
                           if self.tables.get(table, {}).get(entry + ".title")), None)
            result = result or self.tables.get("relics", {}).get(entry.rsplit(".", 1)[-1] + ".title", key)
        elif sep and prefix in ("REST", "ALT"):
            table = "rest_site_ui" if prefix == "REST" else "card_reward_ui"
            result = self.tables.get(table, {}).get(f"OPTION_{entry}.name", key)
        elif sep and prefix == "MAPNODE":
            result = self.room(entry)
        elif sep and prefix == "REWARD":
            result = REWARDS.get(entry, key)
        elif key == "SHOP:CARD_REMOVAL":
            result = "カード削除"
        else:
            for alias in (*self.aliases.get(key, ()), key):
                kind, _, entry = alias.partition(".")
                table = self.tables.get(self.TABLES.get(kind), {})
                title = table.get(entry + ".title") or table.get(entry + ".name")
                if title:
                    result = title
                    break
        if key == "MONSTER.TEST_SUBJECT":
            result = result.removesuffix(" #C{Count}")
        return re.sub(r"\[/?[a-zA-Z_]+[^\]]*\]", "", result)


def entity(names, value, row):
    if value is None:
        return ""
    kind, key, zone, extra = value
    if kind == TokenKind.CREATURE:
        if zone == Zone.ALLY:
            return "自分"
        shared = sum(enemy["n"] == key for enemy in row.get("en", []))
        return names(key) + (f" #{extra}" if shared > 1 else "")
    if kind == TokenKind.MAP_NODE:
        return f"{names(key)}（行{extra[0]}・列{extra[1]}）"
    if kind == TokenKind.OPTION:
        amount, auxiliary = extra
        return names(auxiliary if key <= 1 and auxiliary > 1 else key) + (f" {amount}" if amount else "")
    return names(key)


def action_label(names, candidate, row, observation, index):
    kind, first, second, key, a, b, c = candidate
    label, target = (observed_card_name(names, observation, token)
                     if value and value[0] == TokenKind.CARD else entity(names, value, row)
                     for value, token in zip((first, second), observation.cand_ints[index, 1:3], strict=True))
    if kind in (ActionKind.PLAY_CARD, ActionKind.USE_POTION, ActionKind.SELECT_CARD):
        return ("使用 " if kind == ActionKind.USE_POTION else "") + label + (f" → {target}" if target else "")
    if kind == ActionKind.EVENT_OPTION:
        return label + (f" ＋ {target}" if target else "")
    return {
        ActionKind.END_TURN: "ターン終了", ActionKind.DISCARD_POTION: f"廃棄 {label}",
        ActionKind.CONFIRM_SELECTION: "確定", ActionKind.PICK_CARD_REWARD: label,
        ActionKind.CARD_REWARD_ALT: names(key), ActionKind.PICK_BUNDLE: f"パック {a + 1}",
        ActionKind.TAKE_REWARD: f"取得 {label}", ActionKind.LEAVE: "退出／スキップ",
        ActionKind.REST_OPTION: label, ActionKind.BUY: f"購入 {label}（{a}G）",
        ActionKind.MAP_MOVE: f"移動 {label}", ActionKind.PICK_RELIC: f"取得 {label}",
        ActionKind.SKIP_RELIC: "レリックをスキップ",
        ActionKind.MINIGAME_CELL: f"マス ({a}, {b}) · {'大' if c else '小'}",
    }.get(kind, f"行動 {kind} {label}".rstrip())


def request(process, op, **fields):
    process.send({"op": op, **fields})
    return process.recv()


def reset_options(seed, game_mode="standard"):
    return dict(mode="run", game_mode=game_mode, character="FOOL", ascension=10, seed=seed, snapshots=True,
                route_summary=True, loop_cut=True, stall_turns=20)


def restore(process, seed, rows, game_mode="standard"):
    return env.parse(request(process, "reset", **reset_options(seed, game_mode),
                             replay=[row["a"] for row in rows]))


def frame_signature(row):
    return {key: row[key] for key in ("d", "g", "c")}


def verify_frame(observation, row, index):
    generated = describe_observation(observation, 0, np.zeros(observation.num_actions))
    if frame_signature(row) != frame_signature(generated):
        raise ValueError(f"判断 #{index + 1} がリプレイと一致しません。ゲーム版と実行条件を確認してください")


def player_state(process):
    return json.loads(json.loads(request(process, "player"))["snapshot"])


@dataclass(frozen=True)
class DeckCard:
    key: str
    upgrades: int
    enchantment: str | None
    amount: int | None

    @classmethod
    def from_snapshot(cls, card):
        enchantment = card.get("enchantment") or {}
        return cls(card["id"], card.get("current_upgrade_level", 0), enchantment.get("id"), enchantment.get("amount"))


def card_name(names, key, upgrades=0):
    base = key.rstrip("+")
    return names(base) + "+" * (len(key) - len(base) + upgrades)


def enchantment_name(names, key, amount):
    return names(key) + (f" {amount}" if amount not in (None, 0, 1) else "")


def deck_card_name(names, card):
    base = card_name(names, card.key, card.upgrades)
    return base + (f"［{enchantment_name(names, card.enchantment, card.amount)}］" if card.enchantment else "")


def observed_card_name(names, observation, token):
    _, key, _, _, enchantment = observation.tok_ints[token]
    features = observation.tok_feats[token]
    card = DeckCard(names.vocab[key], round(float(features[3])),
                    names.vocab[enchantment] if enchantment > 1 else None, round(float(features[13])))
    return deck_card_name(names, card)


def resources(names, snapshot):
    cards = Counter(DeckCard.from_snapshot(card) for card in snapshot.get("deck", []))
    return {
        "hp": snapshot.get("current_hp", 0), "max_hp": snapshot["max_hp"], "gold": snapshot.get("gold", 0),
        "deck": [{"name": deck_card_name(names, card), "count": count,
                  **({"enchantment": {"id": card.enchantment, "name": names(card.enchantment), "amount": card.amount}}
                     if card.enchantment else {})}
                 for card, count in cards.items()],
        "relics": [names(relic["id"]) for relic in snapshot.get("relics", [])],
        "potions": [{"slot": potion["slot_index"], "name": names(potion["id"])}
                    for potion in snapshot.get("potions", [])],
        "potion_slots": snapshot["max_potion_slot_count"],
    }


def card_changes(names, before, after):
    def forms(snapshot):
        grouped = defaultdict(Counter)
        for card in snapshot.get("deck", []):
            grouped[card["id"], card.get("floor_added_to_deck")][DeckCard.from_snapshot(card)] += 1
        return grouped

    old_forms, new_forms = forms(before), forms(after)
    entries = []
    for identity in dict.fromkeys((*old_forms, *new_forms)):
        removed = old_forms[identity] - new_forms[identity]
        added = new_forms[identity] - old_forms[identity]
        for new, count in added.items():
            # 同じ版のカードが一意に対応するときだけ、付与や強化として報告する。
            matches = [old for old in removed if removed[old] and
                       (old.upgrades == new.upgrades or (old.enchantment, old.amount) == (new.enchantment, new.amount))]
            if len(matches) == 1:
                old = matches[0]
                paired = min(count, removed[old])
                removed[old] -= paired
                count -= paired
                previous, current = deck_card_name(names, old), deck_card_name(names, new)
                if old.upgrades != new.upgrades:
                    label = "強化" if new.upgrades > old.upgrades else "強化段階の変化"
                elif not old.enchantment:
                    label = "エンチャント付与"
                elif not new.enchantment:
                    label = "エンチャント解除"
                else:
                    label = "エンチャント変化"
                entries.extend([f"{label} {previous} → {current}"] * paired)
            entries.extend([f"取得 カード {deck_card_name(names, new)}"] * count)
        entries.extend(f"削除 カード {deck_card_name(names, old)}" for old in removed.elements())
    return entries


def changes(names, before, after, done):
    entries = card_changes(names, before, after)
    for collection, label, lost in (("relics", "レリック", "削除"), ("potions", "ポーション", "消費／廃棄")):
        previous = Counter(item["id"] for item in before.get(collection, []))
        current = Counter(item["id"] for item in after.get(collection, []))
        entries.extend(f"取得 {label} {names(key)}" for key in (current - previous).elements())
        entries.extend(f"{lost} {label} {names(key)}" for key in (previous - current).elements())
    for field, label in (("gold", "ゴールド"), ("max_hp", "最大HP"), ("current_hp", "HP")):
        amount = after.get(field, 0) - before.get(field, 0)
        if amount and not (done and field == "current_hp"):
            entries.append(f"{label} {amount:+d}")
    return entries


def reward_options(process, names, observation, options, selected, before):
    choices = json.loads(request(process, "state"))["choices"]
    if len(choices) != len(options):
        raise ValueError("報酬の候補数がエンジンの詳細表示と一致しません")
    offers = []
    for index, (option, choice) in enumerate(zip(options, choices, strict=True)):
        if choice[0] != "reward":
            continue
        kind, value = choice[1:]
        if kind == "CARDS" and value is not None:
            cards = shown_reward_cards(names, observation, index, value)
            option["label"] = "カード報酬を見る → " + "、".join(cards)
        elif kind == "GOLD":
            option["label"] = f"取得 ゴールド {value}"
        elif kind in ("POTION", "RELIC") and value is not None:
            option["label"] = "取得 " + names(f"{kind}.{value}")
        offers.append(option["label"])
    blocked = []
    if len(before.get("potions", [])) == before["max_potion_slot_count"]:
        blocked = [names(int(vid)) + "（ポーション枠満杯）"
                   for kind, vid, zone, *_ in observation.tok_ints if kind == TokenKind.POTION and zone == Zone.OFFER]
    return blocked, offers + blocked if choices[selected][0] == "leave" else []


def unavailable_shop_items(names, row, observation):
    if observation.decision != DecisionKind.SHOP:
        return []
    shop = row.get("shop")
    if not shop and (observation.extra or {}).get("shop"):
        shop = describe_observation(observation, 0, np.zeros(observation.num_actions)).get("shop")
    if not shop:
        return []
    items = []
    for kind, key, cost, stocked, affordable, upgrades, used in shop["it"]:
        reasons = []
        if used:
            reasons.append("この店で利用済み")
        elif not stocked:
            reasons.append("売り切れ")
        else:
            if not affordable:
                reasons.append(f"あと{cost - shop['g']}G")
            if kind == 2 and shop["full"]:
                reasons.append("ポーション枠満杯")
        if not reasons:
            continue
        known = 0 <= key < len(names.vocab)
        if kind == 0 and known:
            label = card_name(names, names.vocab[key], upgrades)
        elif kind == 3:
            label = names("SHOP:CARD_REMOVAL")
        elif known:
            label = names(key)
        else:
            label = {0: "カード", 1: "レリック", 2: "ポーション"}.get(kind, "商品")
        items.append(f"{label}（{cost}G · {'・'.join(reasons)}）")
    return items


def shown_reward_cards(names, observation, index, keys):
    labels = [card_name(names, "CARD." + key) for key in keys]
    reference = observation.cand_ints[index, 1]
    group = observation.tok_ints[reference, 2]
    if group not in (Zone.REWARD_GROUP1, Zone.REWARD_GROUP2, Zone.REWARD_GROUP3):
        return labels
    shown = defaultdict(deque)
    for token, (kind, key, zone, *_) in enumerate(observation.tok_ints):
        if kind == TokenKind.CARD and zone == group:
            base = card_name(names, names.vocab[key], round(float(observation.tok_feats[token, 3])))
            shown[base].append(observed_card_name(names, observation, token))
    if Counter(labels) == Counter({label: len(offers) for label, offers in shown.items()}):
        return [shown[label].popleft() for label in labels]
    return labels


def recorded_map(process, names, act, rows):
    info = json.loads(request(process, "runinfo"))
    act_info = info["acts"][act]
    return {
        "act": act + 1, "title": names("ACT." + act_info["id"]),
        "bosses": [names("ENCOUNTER." + act_info[key]) for key in ("boss", "boss2") if act_info.get(key)],
        "nodes": [{"row": row, "col": col, "kind": kind, "label": names.room(kind), "children": children}
                  for row, col, kind, children in info["map"]],
        "visited": [row["c"][row["a"]][1][3] for row in rows if row["g"][0] == act and row["d"] == DecisionKind.MAP
                    and row["c"][row["a"]][0] == ActionKind.MAP_MOVE],
    }


def page_indices(rows, floor, act, page, page_size):
    matches = [i for i, row in enumerate(rows)
               if row["g"][1] == floor and (act is None or row["g"][0] == act - 1)]
    if not matches:
        raise ValueError(f"リプレイに {floor}階の判断がありません")
    acts = sorted({rows[i]["g"][0] + 1 for i in matches})
    if len(acts) > 1:
        raise ValueError(f"{floor}階は Act {', '.join(map(str, acts))} にまたがります。--act で指定してください")
    pages = (len(matches) + page_size - 1) // page_size
    if not 1 <= page <= pages:
        raise ValueError(f"ページは 1–{pages} から指定してください")
    offset = (page - 1) * page_size
    return matches[offset:offset + page_size], pages


def describe_frame(names, observation, row, before, index):
    hand_tokens = (i for i, (kind, _, zone, *_) in enumerate(observation.tok_ints)
                   if kind == TokenKind.CARD and zone == Zone.HAND)
    hand = [observed_card_name(names, observation, token) + (f"（{cost}）" if cost >= 0 else "")
            for token, (_, _, cost, *_) in zip(hand_tokens, row.get("hand", []), strict=True)]
    enemies = []
    for enemy in row.get("en", []):
        if enemy["al"]:
            label = entity(names, [TokenKind.CREATURE, enemy["n"], Zone.ENEMY, enemy["s"]], row)
            damage, hits, flags = enemy.get("it", (0, 0, []))
            intents = [label for label, flag in zip(INTENTS, flags) if flag]
            if hits and intents and intents[0] == "攻撃":
                intents[0] += f" {damage}" + (f"×{hits}" if hits > 1 else "")
            enemies.append({"name": label, "hp": enemy["hp"], "max_hp": enemy["m"],
                            "block": enemy["b"], "intents": intents})
    return {
        "step": index + 1, "kind": DECISIONS[row["d"]], "selected": row["a"] + 1,
        "options": option_labels(names, row, observation),
        "unavailable_shop": unavailable_shop_items(names, row, observation),
        "before": resources(names, before), "hand": hand, "enemies": enemies,
        "turn": row["g"][7] if observation.in_combat else None,
        "energy": row["g"][5] if observation.in_combat else None,
        "block": row.get("pl", {}).get("b", 0),
    }


def describe_step(process, names, observation, row, before, index):
    selected = row["a"]
    detail = describe_frame(names, observation, row, before, index)
    blocked, skipped = [], []
    if observation.decision == DecisionKind.REWARDS:
        blocked, skipped = reward_options(process, names, observation, detail["options"], selected, before)
    following = env.parse(request(process, "step", action=selected))
    after = player_state(process)
    detail.update(unavailable_rewards=blocked, skipped_rewards=skipped,
                  changes=changes(names, before, after, following.done))
    return detail, following, after


def option_labels(names, row, observation):
    probabilities = dict(row["pr"])
    return [{"label": action_label(names, candidate, row, observation, i), "probability": probabilities.get(i)}
            for i, candidate in enumerate(row["c"])]


def capture(args, names, dll, header, rows, indices, pages):
    act = rows[indices[0]]["g"][0]
    start = indices[0]
    preceding = start > 0 and args.page == 1 and rows[start - 1]["d"] == DecisionKind.MAP
    replay_start = start - int(preceding)
    with tempfile.TemporaryFile() as log:
        process = env._Process(dll, log)
        try:
            observation = restore(process, header["seed"], rows[:replay_start], header["game_mode"])
            before = player_state(process)
            arrival = []
            if preceding:
                ingress = rows[replay_start]
                verify_frame(observation, ingress, replay_start)
                detail, observation, before = describe_step(process, names, observation, ingress, before, replay_start)
                arrival = detail["changes"]
            overview = recorded_map(process, names, act, rows[:start])
            details = []
            for index in indices:
                verify_frame(observation, rows[index], index)
                detail, observation, before = describe_step(process, names, observation, rows[index], before, index)
                details.append(detail)
        except env.EngineError as error:
            raise ValueError(f"AlphaDefect が復元に失敗しました: {error}") from error
        finally:
            process.close()
    return {
        "seed": header["seed"], "checkpoint": header["version"], "game_version": args.version,
        "game_mode": header["game_mode"],
        "win": header["win"], "last_floor": header["floor"], "floor": args.floor,
        "page": args.page, "pages": pages, "map": overview, "arrival": arrival, "decisions": details,
    }


def print_options(options, selected=None):
    for i, option in enumerate(options, 1):
        p = option["probability"]
        probability = "未記録" if p is None else f"{p:.1%}"
        marker = "✓" if i == selected else " "
        print(f"  {marker} {i}. {option['label']} [{probability}]")


def print_text(report, next_page=None):
    layout = report["map"]
    game_mode = " · Dread" if report["game_mode"] == "dread" else ""
    print(f"Fool A10{game_mode} · {report['game_version']} · seed {report['seed']} · v{report['checkpoint']}")
    print(f"Act {layout['act']} {layout['title']} · {report['floor']}階 · {report['page']}/{report['pages']}ページ")
    print("ボス " + " → ".join(layout["bosses"]))
    if report["arrival"]:
        print("入室時 " + "／".join(report["arrival"]))
    previous = None
    for step in report["decisions"]:
        before = step["before"]
        turn = f" T{step['turn']} · {step['energy']}エナジー · ブロック {step['block']}" if step["turn"] is not None else ""
        print(f"\n#{step['step']} {step['kind']} · HP {before['hp']}/{before['max_hp']} · {before['gold']}G" + turn)
        equipment = {key: before[key] for key in ("deck", "relics", "potions", "potion_slots")}
        if equipment != previous:
            cards = [item["name"] + (f" ×{item['count']}" if item["count"] > 1 else "") for item in before["deck"]]
            print("  デッキ " + "、".join(cards))
            print("  レリック " + ("、".join(before["relics"]) or "なし"))
            print(f"  ポーション {len(before['potions'])}/{before['potion_slots']} " +
                  ("、".join(item["name"] for item in before["potions"]) or "なし"))
            previous = equipment
        if step["hand"]:
            print("  手札 " + "、".join(step["hand"]))
        if step["enemies"]:
            print("  敵 " + "／".join(f"{enemy['name']} {enemy['hp']}/{enemy['max_hp']} HP" +
                                     (f" ブロック {enemy['block']}" if enemy["block"] else "") +
                                     ("（" + "・".join(enemy["intents"]) + "）" if enemy["intents"] else "")
                                     for enemy in step["enemies"]))
        print_options(step["options"], step["selected"])
        for label, key in (("購入不可", "unavailable_shop"), ("表示のみ", "unavailable_rewards"),
                           ("見送り", "skipped_rewards"), ("結果", "changes")):
            if step[key]:
                print(f"  {label} " + "／".join(step[key]))
    if report["page"] < report["pages"]:
        continuation = next_page or f"--page {report['page'] + 1}"
        print(f"\n続き {continuation}")


def evaluation_dir(path, header):
    directory = path.parent
    if directory.parent.name == "replays" and header.get("experiment_id"):
        if directory.name != header["experiment_id"]:
            raise ValueError("リプレイの実験 ID と保存先が一致しません")
        directory = directory.parent
    return directory.parent if directory.name == "replays" else None


def load_replay(path, identity):
    with gzip.open(path, "rt", encoding="utf-8") as replay:
        header, *rows = map(json.loads, replay)
    if not rows or header.get("steps") != len(rows):
        raise ValueError("リプレイの判断数がヘッダーと一致しません")
    directory = evaluation_dir(path, header)
    metadata_sources = [header.get("identity", {})]
    if directory and (manifest := directory / "manifest.json").is_file():
        manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
        metadata_sources.append(manifest_data)
        if "mode" in manifest_data:
            if header.setdefault("game_mode", manifest_data["mode"]) != manifest_data["mode"]:
                raise ValueError("リプレイと manifest のゲームモードが一致しません")
    if header.setdefault("game_mode", "standard") not in ("standard", "dread"):
        raise ValueError("固定した AlphaDefect ホストが受け付けるゲームモードは standard と dread です")
    for metadata in metadata_sources:
        mismatch = [key for key in identity if key in metadata and identity[key] != metadata[key]]
        if mismatch:
            raise ValueError(f"リプレイと現在のビルドが一致しません: {', '.join(mismatch)}")
    return header, rows


def is_original_run(header):
    return (not header.get("parent") and header["win"] is not None
            and header.get("source") == "run_search --replays"
            and str(header.get("arm", "")).startswith("search:"))


def replay_history(path, header, identity):
    pending = []
    seen = set()
    while True:
        path = path.resolve()
        if path in seen:
            raise ValueError("リプレイの分岐履歴が循環しています")
        seen.add(path)
        comparison = header.get("comparison", {})
        if "interventions" in comparison:
            base, history = Path(comparison["baseline"]), comparison["interventions"]
            break
        if not (parent := header.get("parent")):
            base, history = path, []
            break
        if comparison.get("step"):
            pending.append({"step": comparison["step"], "label": comparison["label"]})
        elif header.get("source") == "lab branch":
            match = re.fullmatch(r"(choice|route|search)-(\d+)\.jsonl\.gz", path.name)
            if match:
                kind, number = match.groups()
                step = int(number)
                description = {"choice": "一手変更", "route": "進路変更", "search": "戦闘探索"}[kind]
                pending.append({"step": step, "label": f"#{step} {description}（旧記録）"})
        path = Path(parent)
        header, _ = load_replay(path, identity)
    for item in reversed(pending):
        if item not in history:
            history = [previous for previous in history if previous["step"] < item["step"]] + [item]
    return base, history


def review_run(args, source, game, dll, dotnet, identity):
    header, rows = load_replay(args.replay, identity)
    indices, pages = page_indices(rows, args.floor, args.act, args.page, args.page_size)
    names = Names(game / "res/localization" / args.language, source / "engine/catalog")
    env.DOTNET = dotnet
    report = capture(args, names, dll, header, rows, indices, pages)
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False))
    else:
        print_text(report)
