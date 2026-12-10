from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.recorded_replay import artifact_payload, capture_from_source


def run(command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)


def npm_command(*arguments: str) -> list[str]:
    node = shutil.which("node")
    if node is not None:
        npm_cli = Path(node).resolve().parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if npm_cli.is_file():
            return [node, str(npm_cli), *arguments]
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if npm is None:
        raise SystemExit("npm was not found on PATH.")
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", npm, *arguments]
    return [npm, *arguments]


def task_dev() -> None:
    node = shutil.which("node")
    vite_entry = WEB / "node_modules" / "vite" / "bin" / "vite.js"
    if node is None or not vite_entry.is_file():
        raise SystemExit("Install apps/web dependencies with npm ci before starting dev.")

    env = os.environ.copy()
    env.setdefault("APP_PROFILE", "sqlite")
    env.setdefault("APP_RUNTIME_MODE", "loopback")
    env.setdefault("API_HOST", "127.0.0.1")
    env.setdefault("PORT", env.get("SWAPGRID_API_PORT", "8000"))
    env.setdefault("VITE_DEV_API_TARGET", f"http://127.0.0.1:{env['PORT']}")
    processes: list[subprocess.Popen] = []
    try:
        processes.append(subprocess.Popen([sys.executable, "api.py"], cwd=ROOT, env=env))
        processes.append(subprocess.Popen([node, str(vite_entry)], cwd=WEB, env=env))
        print("API: http://127.0.0.1:" + env["PORT"], flush=True)
        print("Web: http://127.0.0.1:5173", flush=True)
        while all(process.poll() is None for process in processes):
            time.sleep(0.25)
        failed = [process.returncode for process in processes if process.returncode not in (None, 0)]
        if failed:
            raise SystemExit(f"A development process exited with status {failed[0]}.")
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in processes:
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def task_test() -> None:
    run([sys.executable, "-m", "unittest", "discover", "-v"])
    for target in ("test", "lint", "build"):
        run(npm_command("run", target), cwd=WEB)


def task_replay(port: int) -> None:
    replay_root = WEB / "public" / "replay"
    if not (replay_root / "index.html").is_file():
        raise SystemExit("The checked-in static recorded replay page is missing.")

    class ReplayHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(replay_root), **kwargs)

    server = ThreadingHTTPServer(("127.0.0.1", port), ReplayHandler)
    try:
        print(f"Static recorded replay: http://127.0.0.1:{port}/", flush=True)
        print("Backend/model calls: none. Press Ctrl+C to stop this server.", flush=True)
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def task_build() -> None:
    docker = shutil.which("docker")
    if docker is None:
        raise SystemExit("Docker was not found on PATH.")
    run([docker, "build", "--tag", "swapgrid-desk:local", "."])


def get_local(url: str) -> tuple[int, bytes, str]:
    request = urlsplit(url)
    if request.scheme != "http" or request.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Smoke checks only accept an HTTP loopback URL.")
    with closing(urlopen(url, timeout=4)) as response:
        return response.status, response.read(), response.headers.get("content-type", "")


def task_smoke(base_url: str) -> None:
    base_url = base_url.rstrip("/")
    health_status, health_body, _ = get_local(f"{base_url}/healthz")
    readiness_status, readiness_body, _ = get_local(f"{base_url}/readyz")
    root_status, root_body, root_type = get_local(f"{base_url}/")
    route_status, route_body, route_type = get_local(f"{base_url}/release-preview/check")
    replay_status, replay_body, replay_type = get_local(f"{base_url}/replay/")
    artifact_status, artifact_body, artifact_type = get_local(f"{base_url}/replay/recorded.v1.json")
    source_status, source_body, source_type = get_local(f"{base_url}/replay/recorded-source.v1.json")
    fixture_page_status, fixture_page_body, fixture_page_type = get_local(f"{base_url}/replay/fixture.html")
    fixture_data_status, fixture_data_body, fixture_data_type = get_local(f"{base_url}/replay/fixture.v1.json")
    try:
        health = json.loads(health_body)
        readiness = json.loads(readiness_body)
        artifact = json.loads(artifact_body)
        source = json.loads(source_body)
        fixture = json.loads(fixture_data_body)
    except json.JSONDecodeError as error:
        raise SystemExit(f"A local smoke endpoint returned invalid JSON: {error}") from error

    try:
        capture = capture_from_source(source)
        artifact_payload(artifact, capture)
        replay_artifact_valid = True
    except (ValueError, TypeError):
        replay_artifact_valid = False

    checks = {
        "healthz": health_status == 200 and health == {"status": "ok"},
        "readyz": readiness_status == 200 and isinstance(readiness.get("schema_version"), int),
        "SPA root": root_status == 200 and "text/html" in root_type,
        "SPA fallback": route_status == 200 and root_body == route_body and "text/html" in route_type,
        "static recorded replay": replay_status == 200 and "RECORDED REPLAY" in replay_body.decode("utf-8") and "recorded.v1.json" in replay_body.decode("utf-8"),
        "versioned recorded artifact and source hashes": artifact_status == 200 and source_status == 200 and replay_artifact_valid and "json" in artifact_type and "json" in source_type,
        "separate illustrative fixture": fixture_page_status == 200 and "ILLUSTRATIVE FIXTURE" in fixture_page_body.decode("utf-8") and "html" in fixture_page_type and fixture_data_status == 200 and fixture.get("fixture_kind") == "synthetic_static_replay" and "json" in fixture_data_type,
    }
    for label, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'} {label}")
    print(f"Ready profile={readiness.get('profile')} schema={readiness.get('schema_version')}")
    if not all(checks.values()):
        raise SystemExit("One or more local release smoke checks failed.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Windows-friendly SwapGrid Desk task runner")
    subparsers = parser.add_subparsers(dest="task", required=True)
    subparsers.add_parser("dev", help="Run the loopback API and Vite development server")
    subparsers.add_parser("test", help="Run Python and web unit, lint, and build checks")
    replay = subparsers.add_parser("replay", help="Serve only the checked-in static synthetic replay")
    replay.add_argument("--port", type=int, default=int(os.environ.get("SWAPGRID_REPLAY_PORT", "4190")))
    subparsers.add_parser("build", help="Build the production Docker image")
    smoke = subparsers.add_parser("smoke", help="Smoke-check a local production container")
    smoke.add_argument("--url", default=os.environ.get("SWAPGRID_SMOKE_URL", "http://127.0.0.1:8181"))
    arguments = parser.parse_args()
    {
        "dev": task_dev,
        "test": task_test,
        "replay": lambda: task_replay(arguments.port),
        "build": task_build,
        "smoke": lambda: task_smoke(arguments.url),
    }[arguments.task]()


if __name__ == "__main__":
    main()
