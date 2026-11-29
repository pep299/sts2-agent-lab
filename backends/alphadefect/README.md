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
