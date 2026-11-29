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
REPLAY_PATCH = Path(__file__).with_name("replay-profile.patch")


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
             "localization/eng/", "localization/zhs/", "localization/completion.json"],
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


def replay_project(source, upstream, patch_hash):
    parent = LOCAL / "replay-host-source"
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / f"{upstream}-{patch_hash}"
    if not target.is_dir():
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            staged = Path(directory) / "engine"
            shutil.copytree(source / "engine", staged, ignore=shutil.ignore_patterns("bin", "obj"))
            subprocess.run(["patch", "-p1", "-i", str(REPLAY_PATCH)], cwd=staged, check=True)
            staged.rename(target)
    return target / "Sts2Headless/Sts2Headless.csproj"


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
    commands.add_parser("build-recorder", help="実機の手動ランを記録する Mod をビルドする")
    compare = commands.add_parser("compare-human", help="記録した手動ランを照合して AlphaDefect の判断を出す")
    compare.add_argument("recording", type=Path)
    compare.add_argument("--output", type=Path, required=True)
    point = compare.add_mutually_exclusive_group()
    point.add_argument("--at", type=int, help="指定した決定の直前から分岐する")
    point.add_argument("--first-difference", action="store_true", help="判断が異なる最初の局面から分岐する")
    compare.add_argument("--scope", choices=("run", "fight"), default="run")
    compare.add_argument("--max-steps", type=int, default=6000, help="分岐後の各経路の手数上限")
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
        if args.version == "v0.114.0":
            identity["replay_patch_sha256"] = sha256(REPLAY_PATCH)
        dotnet = find_dotnet(args.dotnet)
        os.environ.update(STS2_ENGINE="csharp", STS2_GAME_DIR=str(game), DOTNET_CLI_TELEMETRY_OPTOUT="1")
        stamp = engine / "identity.json"

        if args.command in {"build-recorder", "compare-human"} and args.version != "v0.114.0":
            parser.error("手動ランの記録と比較は v0.114.0 に対応しています")
        if args.command == "build-recorder":
            project = Path(__file__).with_name("recorder") / "RunRecorder.csproj"
            output = LOCAL / "recorder" / args.version / "sts2-run-recorder"
            subprocess.run([dotnet, "build", project, "-c", "Release", "-o", output,
                            f"-p:GameDataDir={game}"], check=True)
            print(output)
            return
        if args.command == "build":
            stamp.unlink(missing_ok=True)
            if "replay_patch_sha256" in identity:
                project = replay_project(source, upstream, identity["replay_patch_sha256"])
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
        weights = LOCAL / "weights" / WEIGHTS
        if args.command == "compare-human":
            if sha256(weights) != WEIGHTS_SHA256:
                raise ValueError(f"公開重みの SHA-256 が一致しません: {weights}")
            sys.path.insert(0, str(source / "python"))
            from sts2env import env
            from human_replay import compare_human

            env.DOTNET = dotnet
            if not compare_human(args, source, dll, weights, identity | {"weights_sha256": WEIGHTS_SHA256}):
                parser.exit(1)
            return

        seeds = UPSTREAM / "seeds/RV1.json"
        if not 1 <= args.runs <= len(json.loads(seeds.read_text())["seeds"]):
            parser.error("--runs は公開 seed RV1 の件数以内の正の整数を指定してください")
        if args.procs < 1:
            parser.error("--procs は正の整数を指定してください")
        if args.name in {"", ".", ".."} or Path(args.name).name != args.name:
            parser.error("name にはディレクトリ名を1つ指定してください")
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
