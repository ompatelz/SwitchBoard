"""Run a local SDK and routing demo with a disposable Compose project."""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from switchboard.replay import COMPARISON_WORKLOADS


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--semantic", action="store_true", help="include semantic caching")
    parser.add_argument("--runs", type=int, default=1, help="replay passes per policy")
    parser.add_argument("--report", type=Path, help="write the raw replay JSON")
    args = parser.parse_args()
    requests_per_run = sum(len(cases) for cases in COMPARISON_WORKLOADS.values())
    rate_limit = max(120, args.runs * requests_per_run + 2)
    if args.runs < 1 or rate_limit > 100_000:
        parser.error("--runs must be positive and fit the gateway's request limit")
    if shutil.which("docker") is None:
        parser.error("Docker with Compose is required")

    root = Path(__file__).resolve().parents[1]
    key = secrets.token_urlsafe(32)
    env = {
        **os.environ,
        "SWITCHBOARD_API_KEY": key,
        "SWITCHBOARD_TENANT_KEY_HASHES_JSON": json.dumps(
            {"demo": hashlib.sha256(key.encode()).hexdigest()}
        ),
        "SWITCHBOARD_OPENAI_BASE_URL": "http://127.0.0.1:8000/v1",
        "SWITCHBOARD_RATE_LIMIT_REQUESTS": str(rate_limit),
        "SWITCHBOARD_SEMANTIC_CACHE_ENABLED": "false",
        "COMPOSE_PROFILES": "",
    }
    project = f"switchboard-demo-{secrets.token_hex(4)}"
    compose = ["docker", "compose", "-p", project, "-f", str(root / "deploy/compose.yaml")]
    profiles = ["benchmark", "routing", "routing-cache"]
    replay = [
        sys.executable,
        "-m",
        "switchboard.replay",
        "--compare",
        "--runs",
        str(args.runs),
        "--exact-url",
        "http://127.0.0.1:8008",
    ]
    if args.semantic:
        profiles.extend(("embedding", "semantic", "routing-semantic"))
        replay.extend(
            (
                "--semantic-url",
                "http://127.0.0.1:8009",
                "--quality-cache-url",
                "http://127.0.0.1:8010",
            )
        )
    for profile in profiles:
        compose.extend(("--profile", profile))

    try:
        subprocess.run(
            [*compose, "up", "--build", "--wait", "--wait-timeout", "240"], env=env, check=True
        )
        subprocess.run(
            [sys.executable, str(root / "examples/openai_sdk_chat.py")], env=env, check=True
        )
        result = subprocess.run(
            replay, env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8", check=False
        )
        if args.report:
            args.report.write_text(result.stdout, encoding="utf-8")
        if result.returncode and result.stdout:
            print(result.stdout, file=sys.stderr)
        result.check_returncode()
        strategies = json.loads(result.stdout)["strategies"]
        print("\nPolicy          Accepted   Synthetic units")
        for policy, values in strategies.items():
            score = f"{values['acceptable_answers']}/{values['requests']}"
            print(f"{policy:<16}{score:<11}{values['total_synthetic_cost']}")
    except subprocess.CalledProcessError as error:
        subprocess.run([*compose, "logs", "--no-color", "--tail", "40"], env=env, check=False)
        return error.returncode
    finally:
        cleanup = subprocess.run([*compose, "down", "--timeout", "15"], env=env, check=False)
    return cleanup.returncode


if __name__ == "__main__":
    raise SystemExit(main())
