"""固定した AlphaDefect で Fool の通常 A10 と戦闘分岐を検証する。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile


REPO = Path(__file__).resolve().parents[2]
UPSTREAM = REPO / "external/alphadefect"
LOCAL = REPO / "local/alphadefect"
VERSIONS = ("v0.113.1", "v0.114.0")
WEIGHTS = "fool_ema_v24181.pt"
WEIGHTS_SHA256 = "6ea4fdc5fbb49cb61558f45269a3b2194b54b9dce5969662bc64745a0e99241d"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_game_version(metadata, version):
    detected = json.loads(metadata.read_text())["version"]
    if detected != version:
        raise ValueError(f"{metadata}: ゲーム版は {detected} です。要求された版は {version} です")


def prepare_mac(source, output, tool, version):
    resources = source.resolve() / "Contents/Resources"
    metadata = resources / "release_info.json"
    check_game_version(metadata, version)
    if output.exists():
        raise FileExistsError(f"取得済みのゲーム資産: {output}")
    data = resources / f"data_sts2_macos_{platform.machine()}"
    if not (data / "sts2.dll").is_file():
        raise FileNotFoundError(data / "sts2.dll")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "game"
        staged.mkdir()
        for assembly in data.glob("*.dll"):
            shutil.copy2(assembly, staged)
        shutil.copy2(metadata, staged)
        subprocess.run(
            [sys.executable, "-I", tool, resources / "Slay the Spire 2.pck", staged / "res",
             "localization/eng/", "localization/jpn/", "localization/zhs/", "localization/completion.json"],
            check=True,
        )
        if not (staged / "res/localization/eng/cards.json").is_file():
            raise ValueError("英語のカード説明を抽出できませんでした")
        staged.rename(output)
    print(output)


def find_dotnet(command):
    if (path := shutil.which(command)) is None:
        fallback = Path.home() / ".dotnet/dotnet"
        if command != "dotnet" or not fallback.is_file():
            raise FileNotFoundError(f".NET 9 SDK が見つかりません。--dotnet で指定してください: {command}")
        return fallback.resolve()
    return Path(path).absolute()


def run_upstream(source, dotnet, tool, arguments):
    sys.path.insert(0, str(source / "python"))
    from sts2env import env

    # 上流クライアントの既定パスは ~/.dotnet/dotnet。
    env.DOTNET = dotnet
    sys.argv = [str(tool), *map(str, arguments)]
    runpy.run_path(str(tool), run_name="__main__")


def add_review_output(parser):
    parser.add_argument("--page-size", type=int, choices=range(1, 13), default=6, metavar="1-12")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--language", choices=("jpn", "eng"), default="jpn")
    parser.add_argument("--map", type=Path, help="現在の Act のマップを SVG に出力する")


def map_coordinate(value):
    try:
        row, col = map(int, value.split(","))
        if min(row, col) >= 0:
            return row, col
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("座標は 行,列 の順で指定してください")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=VERSIONS[0], choices=VERSIONS)
    parser.add_argument("--dotnet", default="dotnet")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare-mac", help="所有する Mac 版のゲーム資産を専用ディレクトリに準備する")
    prepare.add_argument("app", type=Path)
    commands.add_parser("build", help="指定版のホストをビルドする")
    evaluate = commands.add_parser("evaluate", help="Fool の通常 A10 を公開 seed RV1 で実行する")
    evaluate.add_argument("name", help="結果ディレクトリ名")
    evaluate.add_argument("--runs", type=int, required=True)
    evaluate.add_argument("--sims", type=int, choices=(0, 32), default=0)
    evaluate.add_argument("--device", default="cpu")
    evaluate.add_argument("--procs", type=int, default=1)
    commands.add_parser("verify-branch", help="Fool を含む戦闘で局面の複製と復元を検証する")
    review = commands.add_parser("review", help="リプレイの指定階を復元して選択肢・取得結果・所持品を表示する")
    review.add_argument("replay", type=Path, help="リプレイの .jsonl.gz ファイル")
    review.add_argument("--floor", type=int, required=True)
    review.add_argument("--act", type=int, choices=(1, 2, 3))
    review.add_argument("--page", type=int, default=1)
    add_review_output(review)
    advance = commands.add_parser("advance", help="1マス進み、次の進路選択か終局で行動列を保存する")
    start = advance.add_mutually_exclusive_group(required=True)
    start.add_argument("replay", type=Path, nargs="?", help="復元元のリプレイ")
    start.add_argument("--seed", help="新規ランの seed")
    advance.add_argument("--at", type=int, help="復元元の進路判断番号。既定は保存した停止位置")
    advance.add_argument("--to", type=map_coordinate, metavar="行,列", help="最初の移動先を指定する")
    advance.add_argument("--out", type=Path, required=True, help="新しい .jsonl.gz の保存先")
    add_review_output(advance)
    args = parser.parse_args()

    source = UPSTREAM if args.version == VERSIONS[0] else UPSTREAM / f"game-{args.version}"
    project = source / "engine/Sts2Headless/Sts2Headless.csproj"
    if not project.is_file():
        parser.error("AlphaDefect を取得してください。make alphadefect-deps")
    game = LOCAL / "game" / args.version
    engine = LOCAL / "build" / args.version
    dll = engine / "Sts2Headless.dll"
    try:
        if args.command == "prepare-mac":
            prepare_mac(args.app, game, source / "tools/extract_pck.py", args.version)
            return

        if not (game / "release_info.json").is_file():
            raise FileNotFoundError(f"{game} に {args.version} の資産を用意してください。Mac 版は prepare-mac を使用できます")
        check_game_version(game / "release_info.json", args.version)
        game_hash = sha256(game / "sts2.dll")
        upstream = subprocess.check_output(["git", "-C", UPSTREAM, "rev-parse", "HEAD"], text=True).strip()
        identity = {"upstream_commit": upstream, "game_version": args.version, "game_sha256": game_hash}
        dotnet = find_dotnet(args.dotnet)
        os.environ.update(STS2_ENGINE="csharp", STS2_GAME_DIR=str(game), DOTNET_CLI_TELEMETRY_OPTOUT="1")
        stamp = engine / "identity.json"

        if args.command == "build":
            stamp.unlink(missing_ok=True)
            subprocess.run(
                [dotnet, "build", project, "-c", "Release", "-o", engine,
                 f"-p:Sts2GameVersion={args.version}", f"-p:Sts2GameDir={game}"],
                check=True,
            )
            stamp.write_text(json.dumps(identity | {"host_sha256": sha256(dll)}, indent=2) + "\n")
            return

        identity["host_sha256"] = sha256(dll)
        if not stamp.is_file() or json.loads(stamp.read_text()) != identity:
            raise ValueError("ホストとゲーム資産の識別情報が一致しません。build を実行してください")
        if args.command == "verify-branch":
            run_upstream(source, dotnet, source / "tools/clone/env_fork_demo.py",
                         ["--dll", dll, "--episodes", 2, "--nice", 0])
            return
        if args.command == "review":
            sys.path.insert(0, str(source / "python"))
            from review_run import review_run

            review_run(args, source, game, dll, dotnet, identity)
            return
        if args.command == "advance":
            weights = LOCAL / "weights" / WEIGHTS
            if sha256(weights) != WEIGHTS_SHA256:
                raise ValueError(f"公開重みの SHA-256 が一致しません: {weights}")
            sys.path[:0] = [str(source / "python"), str(source / "tools/future")]
            from advance_run import advance_run

            advance_run(args, source, game, dll, dotnet, weights, identity | {"weights_sha256": WEIGHTS_SHA256})
            return

        seeds = UPSTREAM / "seeds/RV1.json"
        if not 1 <= args.runs <= len(json.loads(seeds.read_text())["seeds"]):
            parser.error("--runs は公開 seed RV1 の件数以内の正の整数を指定してください")
        if args.procs < 1:
            parser.error("--procs は正の整数を指定してください")
        if args.name in {"", ".", ".."} or Path(args.name).name != args.name:
            parser.error("name にはディレクトリ名を1つ指定してください")
        weights = LOCAL / "weights" / WEIGHTS
        if sha256(weights) != WEIGHTS_SHA256:
            raise ValueError(f"公開重みの SHA-256 が一致しません: {weights}")
        output = LOCAL / "results" / args.name
        output.mkdir(parents=True, exist_ok=False)
        manifest = identity | {
            "character": "FOOL", "mode": "standard", "ascension": 10,
            "weights": WEIGHTS, "weights_sha256": WEIGHTS_SHA256,
            "seed_pool": seeds.name, "seed_pool_sha256": sha256(seeds), "runs": args.runs,
            "sims": args.sims, "rooms": "Boss,Elite", "device": args.device, "procs": args.procs,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        run_upstream(source, dotnet, source / "tools/future/run_search.py",
                     ["--character", "FOOL", "--seeds", seeds, "--runs", args.runs, "--ckpt", weights,
                      "--sims", args.sims, "--rooms", "Boss,Elite", "--device", args.device, "--procs", args.procs,
                      "--dll", dll, "--out", output, "--replays", output / "replays"])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
