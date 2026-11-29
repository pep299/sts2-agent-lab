# AlphaDefect

Fool の通常 A10 を公開重みと seed で評価する。ゲーム版に対応する上流ホスト・観測・探索を使う。

## 準備

所有するゲームの v0.113.1 または v0.114.0、.NET 9 SDK、Python 3.12 が必要。以下は Mac 版の例。アプリのパスを対象版のコピーに置き換える。

```bash
make alphadefect-deps
python3.12 -m venv local/alphadefect/venv
local/alphadefect/venv/bin/pip install numpy torch
gh release download weights-v5 --repo hmty-CHEN/AlphaDefect-Public \
  --pattern fool_ema_v24181.pt --dir local/alphadefect/weights

PY=local/alphadefect/venv/bin/python
RUN=backends/alphadefect/run.py
VERSION=v0.113.1
"$PY" "$RUN" --version "$VERSION" prepare-mac "/path/to/SlayTheSpire2.app"
"$PY" "$RUN" --version "$VERSION" build
```

ゲーム資産とビルド結果は `local/alphadefect/` に置く。上流ホストは実行時に `~/.local/share/sls2/user` を使用する。`dotnet` が PATH にない場合は `--dotnet /path/to/dotnet` をサブコマンドの前に指定する。ほかの環境では[上流の準備手順](../../external/alphadefect/README.md#quick-start-play-a-released-network)でゲーム DLL と翻訳データを `local/alphadefect/game/<version>/` に用意し、同じ版の `release_info.json` をそのディレクトリに置く。

## 評価と戦闘分岐

```bash
"$PY" "$RUN" --version "$VERSION" evaluate fool-1131-greedy --runs 1000 --sims 0
"$PY" "$RUN" --version "$VERSION" evaluate fool-1131-search --runs 1000 --sims 32
"$PY" "$RUN" --version "$VERSION" verify-branch
```

短い動作確認は `--runs 1`。探索ありは全ボス・エリート戦を対象にする。CPU で実行し、GPU を使う場合は `--device cuda` を指定する。結果は `local/alphadefect/results/<name>/` の `manifest.json`、上流の `runs_s*.jsonl`、リプレイに残る。勝率を集計するときは要求したラン数に加え、失敗・中断を確認する。

`verify-branch` は上流の自己検査を実行する。戦闘で局面を複製して複数の候補を試し、復元した観測とその後の進行を比較する。任意の戦闘局面を操作する場合も、[上流の局面複製の例](../../external/alphadefect/tools/clone/env_fork_demo.py)を使える。

v0.114.0 を測る場合は `VERSION` と結果名を変え、対応するゲーム資産で準備・ビルドする。v0.113.1 の論文再現と v0.114.0 での測定には同じ公開重みと RV1 を使う。

## 手動ランの記録と比較

対象は v0.114.0 の Fool の単独・通常ラン。実機・AlphaDefect ともにコンテンツの全解放を前提とする。ゲームを新規開始する前に、記録 Mod と上流ホストをビルドする。

```bash
VERSION=v0.114.0
"$PY" "$RUN" --version "$VERSION" build-recorder
"$PY" "$RUN" --version "$VERSION" build
```

Mac では、ビルド先 `local/alphadefect/recorder/v0.114.0/sts2-run-recorder/` の `sts2-run-recorder.dll` と `sts2-run-recorder.json` を、同じゲームビルドのアプリの `Contents/MacOS/mods/sts2-run-recorder/` に置く。ゲームの設定で Mod を有効にして起動し、ログの `[Agent Lab Recorder] ready` を確認する。

通常どおりプレイすると、ゲームのユーザーデータディレクトリの `agent-lab-recordings/` にランごとのフォルダができる。起動時に `STS2_RUN_RECORDINGS` を指定すると保存先を変更できる。各フォルダには `decisions.jsonl` とゲームが保存した地点のセーブが入る。比較にはそのフォルダを渡す。

```bash
"$PY" "$RUN" --version "$VERSION" compare-human "$RECORDING" \
  --output local/alphadefect/results/my-run-fight --first-difference --scope fight
```

`--first-difference --scope fight` は戦闘中の最初の判断差から、実際の一手と AlphaDefect の一手を起点に戦闘終了まで進める。両方とも二手目からは同じ公開重みで選ぶ。`--scope run` はラン終端まで進める。`--at N` は `report.json` の決定番号から分岐する。分岐指定を省くと記録した局面ごとの判断だけを比較する。金・遺物の受け取りも入力として再生し、方策は探索なしで評価する。

`report.json` に照合できた決定、違った一手、分岐の終点が残る。再現条件や候補がずれた場合は、最初の不一致と直前までに確認できた決定が残る。部屋単位のセーブは再現調査用で、比較時は開幕から記録を再生する。ゲームを閉じて再開した後の区間には別の記録が作られる。
