# sts2-agent-lab

Slay the Spire 2のAIエージェント開発に向けた調査・実験。

[比較・分析用の補完ログ](data/spire-codex/README.md)は `data/spire-codex/*.jsonl` に置く。各ログ内に元ログの所在と補完値の出所を記録する。

- [AlphaDefect](backends/alphadefect/README.md)で、実機のプレイを記録し、同じ局面を再生して別の一手と結果を比較する。実機の記録は v0.114.0 の Fool の単独・通常ランが対象。公開重みを使った Fool A10 の評価は v0.113.1 と v0.114.0 に対応する。依存の取得は `make alphadefect-deps`。
- [Mentor の Rust シミュレータ](backends/mentor_simulator/README.md)は、ゲーム DLL なしで起動できる。人間やチャットで選んだ行動を `Session` で実行し、ランを記録・保存・再開・分岐する。Python 拡張の準備は `make mentor-deps mentor-build`。
