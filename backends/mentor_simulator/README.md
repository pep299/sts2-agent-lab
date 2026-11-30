# MentorのRustシミュレータ

リポジトリのルートでPython 3.11以降を使い、固定したMentorのPython拡張をビルドする。

```bash
make mentor-deps mentor-build
```

## 起動

`PYTHONPATH`にビルド済み拡張のある`local/mentor`を追加し、リポジトリのルートから`Session`を読み込む。

```bash
PYTHONPATH=local/mentor python3 - <<'PY'
from backends.mentor_simulator.session import Session

session = Session.start(seed=7)
print(session.config)
print(session.observe()["actions"])
PY
```

| 操作口 | 用途 |
| --- | --- |
| `Session.start(...)` | 新規ランを開始する。未指定の引数には既定値を使う |
| `session.observe()` | 現在の状態・選択肢を取得する |
| `session.act(action)` | Mentorの行動辞書を実行し、前後の状態と戦闘ログを返す |
| `session.save(path)` | 開始条件と行動列をJSONへ保存する |
| `Session.load(path)` | 保存した開始条件と行動列で再開する |
| `session.fork(after_steps)` | 先頭N行動まで再生した別のSessionを作る。0は開始直後 |

開始条件の指定は`character`・`ascension_level`・`seed`・`game_version`等の引数へ渡す。「サイレント、A5」は`character`が`Silent`、`ascension_level`が`5`。文字列seedも渡せる。未指定の引数は渡さず、実行コードの既定値を使う。

## 対話での進行

人間やチャットのエージェントが行動を選び、Mentorがゲームルールを適用する。進行・表示はユーザーの明示指示を優先する。

最初にゲーム版・キャラクター・アセンション・実際に使用したseed・HP・所持金、現在Actのマップ画像とネオー等のエンシェントの全選択肢・効果を提示し、選択・移動前に停止する。開始条件は`session.config`から読み、seed未指定時の値も表示する。再開・分岐でseedを引き直さない。

### 取得・行動

- 進行には`session.act`を使い、`session.rm`は参照に使う。`take_action`・`force_*`・`debug_*`・`set_player`を直接呼ばない。`combat_state()`は複製なので、その`apply()`ではラン本体を進められない。
- 行動の直前に選択肢を取り直す。手札・敵・報酬の添字を前の行動から再利用しない。
- 戦闘中の現在HP・ブロック・エナジーは`state['combat']['player']`から読む。`run_hp`・`run_max_hp`は非戦闘時に使う。
- イベントは`state['event_options']`、休憩は`rest_options`、報酬は`card_reward`、ショップは`shop`を読む。カード削除・強化等の追加選択肢は`session.rm.card_removal_options()`・`smith_options()`等を参照する。
- v0.113.0の名前と説明は、`external/spire-mentor/sts2-pycli/localization_eng_v0.113.0/`内の`cards.json`・`relics.json`・`potions.json`等を参照できる。キーは`BASH.title`・`BASH.description`等。未解決の`{変数}`を推測した数値で埋めず、別版の説明を流用しない。
- 操作例外や未対応処理は、行動辞書と直前状態を添えて報告し、そこで停止する。ゲーム効果の適用はMentorに任せる。

### 停止する場所

- 初期マップ、エンシェント、イベント、休憩、ショップ、カード・レリック報酬で選択肢を提示して停止する。既に指定された選択やルートの範囲は実行してよい。
- 「次の戦闘」では、その戦闘を進めて終了後に内容と報酬を示す。途中に未指定のイベント・休憩・ショップがあれば選択前に止まる。
- 戦闘中のカード・対象・カード選択では、被ダメージと資源の消費を考慮する。
- ポーションは許可された範囲で使う。許可がない状態で使いたい場合は、使用案と温存案を提示して止まる。

### 表示する内容

マップはエンジンのノードと接続から、列・行・部屋種別・現在地が読める接続線付き画像を表示する。列番号は`col`値で統一する。画像を表示できなければノードと接続の表を示す。

戦闘では次を示す。

1. 開始時：自分と敵全員のHP・ブロック・状態・意図、エナジー、デッキ、レリック、ポーション。
2. 各ターン：開始手札の全カードと現在コスト、敵意図、プレイ順・対象・追加ドロー・効果、実際の敵行動、終了時HPと資源。
3. 終了時：ターン数、HP変化、使用ポーション、残り資源、報酬の全選択肢。

根拠は`session.history`内の`before`・`after`・`combat_log`。戦闘が終わると`after['combat']`は`None`になる。戦闘終了時の敵行動や効果は行動記録の`combat_log`を読む。`combat_log_dropped > 0`なら欠落を明記する。取得できない値や履歴を、結果から再構成しない。

### 分岐・保存再開

比較中は元のSessionを保持し、`fork`で作った別のSessionで変更案を実行する。変更行動・終了地点・HP・消耗品・デッキの差を示す。別案の採用が指示されたら、そのSessionを以降の進行に使い、採用中の保存JSONを更新する。

選択・戦闘終了・分岐採用後に保存し、採用中の保存JSONのパスを示す。保存JSONには開始条件と行動列が入る。再開はラン開始時と同じビルドのPython拡張を読み込み、`Session.load(path)`で行動列を再生する。
