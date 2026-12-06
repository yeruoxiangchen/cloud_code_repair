"""Detached lifecycle for the fixed SWT pilot, its model and private containers."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

from evaluate_swt import BENCH, DATA, DOCKER, HERE, ROOT, SOCKET, identity, save, run_label


def alive(runtime):
    return bool(runtime.get("pid") and identity(runtime["pid"]) == runtime.get("start_ticks"))


def child_stop(proc):
    if proc is None or proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


def ensure_daemon():
    from evaluate_swt import docker
    def ready():
        client = None
        try:
            client = docker.DockerClient(base_url="unix://" + str(SOCKET), timeout=2)
            return client.ping()
        except docker.errors.DockerException:
            return False
        finally:
            if client is not None:
                client.close()
    if ready():
        return
    runtime = BENCH / "docker-runtime"
    env = dict(os.environ)
    env.update(PATH=str(DOCKER.parent) + ":" + env["PATH"],
               DOCKER_CONFIG=str(BENCH / "docker-config"), XDG_RUNTIME_DIR=str(runtime),
               DOCKERD_ROOTLESS_ROOTLESSKIT_STATE_DIR=str(runtime / "rootlesskit"),
               DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK="false")
    # A rootless namespace reaches the host's local proxy through its gateway.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        if env.get(key):
            parsed = urlsplit(env[key])
            if parsed.hostname in ("127.0.0.1", "localhost"):
                env[key] = env[key].replace(parsed.hostname, "10.0.2.2")
    with (runtime / "daemon.log").open("wb") as log:
        process = subprocess.Popen([str(DOCKER.parent / "dockerd-rootless.sh"), "--config-file",
            str(BENCH / "docker-config/daemon.json"), "--host", "unix://" + str(SOCKET),
            "--pidfile", str(runtime / "docker.pid")], env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    save(runtime / "identity.json", {"pid": process.pid, "start_ticks": identity(process.pid)})
    (runtime / "launcher.pid").write_text(str(process.pid))
    for _ in range(80):
        if ready():
            return
        if process.poll() is not None:
            raise RuntimeError("Rootless Docker failed; inspect docker-runtime/daemon.log")
        time.sleep(.25)
    raise RuntimeError("Rootless Docker startup timed out")


def run(args, folder):
    model = worker = None
    runtime = {"pid": os.getpid(), "start_ticks": identity(os.getpid()), "status": "starting",
        "started_at": time.time(), "gpu": args.gpu, "resources_released": False,
        "model_memory_budget_mib": 21000, "model_context_tokens": 32768, "output": str(folder)}
    save(folder / "runtime.json", runtime)
    import hashlib
    from importlib.metadata import version
    import zipfile
    source_names = ["evaluate_swt.py", "swt_control.py", "swt_probe.py", "swt_image_metadata.py", "swt_python.sh", "swt_dependencies.py", "swt_django.py", "requirements-swt-optional.txt", "verify_swt_runtime.py", "run_swt.sh", "local_model.sh",
        "repair_engine.py", "repair_localize.py", "repair_context.py", "repair_revision.py", "repair_symbols.py",
        "repair_selftest.py", "repair_quality.py", "repair_test_review.py", "repair_snapshot.py",
        "unittest_probe.py", "mutation_probe.py", "sandbox_links.py", "evaluation_protocol.json", "requirements-swt.txt"]
    sources = {}
    with zipfile.ZipFile(folder / "source-snapshot.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for name in source_names:
            blob = (HERE / name).read_bytes()
            sources[name] = hashlib.sha256(blob).hexdigest()
            archive.writestr(name, blob)
        for name, path in {"upstream/swt_log_parsers.py": BENCH / "upstream/src/log_parsers.py",
                           "upstream/LICENSE": BENCH / "upstream/LICENSE"}.items():
            blob = path.read_bytes()
            sources[name] = hashlib.sha256(blob).hexdigest()
            archive.writestr(name, blob)
    save(folder / "source-manifest.json", {"sha256": sources, "python": sys.version,
         "dependencies": {name: version(name) for name in ("docker", "aiohttp", "pyarrow", "coverage", "mutmut")}})
    def on_signal(sig, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, on_signal)
    try:
        ensure_daemon()
        query = subprocess.check_output(["nvidia-smi", "-i", str(args.gpu),
            "--query-gpu=uuid,memory.free", "--format=csv,noheader,nounits"], text=True).strip()
        uuid, free = query.split(",")
        if int(free) < 21000:
            raise RuntimeError(f"GPU {args.gpu} has {free.strip()} MiB free; requires 21000 MiB")
        key = folder / "model.key"
        import secrets
        key.write_text(secrets.token_urlsafe(32)); key.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
        with (folder / "model.log").open("wb") as log:
            model = subprocess.Popen(["bash", "-c", 'source "$1/local_model.sh"; repair_model "$2" "$3" "$4" 1 2048 32768',
                "swt-model", str(HERE), uuid.strip(), str(port), str(key)], stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        runtime.update(status="loading_model", model_pid=model.pid, model_port=port)
        save(folder / "runtime.json", runtime)
        subprocess.run(["bash", "-c", 'source "$1/local_model.sh"; repair_wait_model "$2" "$3" "$4"',
            "swt-wait", str(HERE), str(port), str(key), str(model.pid)], check=True)
        command = [sys.executable, "-B", str(HERE / "evaluate_swt.py"), "--output", str(folder / "evaluation"),
                   "--model-port", str(port), "--model-key", str(key)]
        if args.first_only:
            command.append("--first-only")
        if args.inherit_from:
            command.extend(["--inherit-from", str(ROOT / args.inherit_from / "evaluation")])
        if args.generation_from:
            command.extend(["--generation-from", str(ROOT / args.generation_from / "evaluation")])
        env = dict(os.environ, SWT_GPU=str(args.gpu))
        with (folder / "evaluation.log").open("wb") as log:
            worker = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        runtime.update(status="running", worker_pid=worker.pid)
        save(folder / "runtime.json", runtime)
        while worker.poll() is None:
            if model.poll() is not None:
                raise RuntimeError("Model service exited; inspect model.log")
            runtime["updated_at"] = time.time()
            save(folder / "runtime.json", runtime)
            time.sleep(3)
        if worker.returncode:
            raise RuntimeError(f"Evaluation exited {worker.returncode}; inspect evaluation.log")
        runtime.update(status="complete_review_required", finished_at=time.time())
    except KeyboardInterrupt:
        runtime.update(status="cancelled", finished_at=time.time())
    except BaseException as exc:
        runtime.update(status="failed", error=f"{type(exc).__name__}: {exc}", finished_at=time.time())
        raise
    finally:
        child_stop(worker)
        child_stop(model)
        from evaluate_swt import docker
        with contextlib.suppress(docker.errors.DockerException):
            client = docker.DockerClient(base_url="unix://" + str(SOCKET), timeout=10)
            try:
                for container in client.containers.list(all=True,
                        filters={"label": "cloud-code-repair.swt=" + run_label(folder / "evaluation")}):
                    container.remove(force=True)
            finally:
                client.close()
        runtime["resources_released"] = True
        runtime["updated_at"] = time.time()
        save(folder / "runtime.json", runtime)


def status(folder):
    runtime_path = folder / "runtime.json"
    if not runtime_path.exists():
        print(json.dumps({"status": "not_started", "output": str(folder)}, indent=2)); return
    runtime = json.loads(runtime_path.read_text())
    runtime["process_alive"] = alive(runtime)
    evaluation = folder / "evaluation/status.json"
    if evaluation.exists():
        runtime["evaluation"] = json.loads(evaluation.read_text())
    print(json.dumps(runtime, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["start", "run", "status", "watch", "stop"])
    parser.add_argument("--tag", default="pilot20_final")
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--first-only", action="store_true")
    parser.add_argument("--inherit-from")
    parser.add_argument("--generation-from")
    args = parser.parse_args()
    if not args.tag.replace("_", "").replace("-", "").isalnum():
        parser.error("tag must use letters, digits, underscores or hyphens")
    folder = ROOT / args.tag
    if args.command == "start":
        folder.mkdir(parents=True, exist_ok=True)
        if (folder / "runtime.json").exists():
            raise SystemExit("Run already exists. Inspect its status or use a new tag; no automatic restart.")
        command = [sys.executable, "-B", __file__, "run", "--tag", args.tag, "--gpu", str(args.gpu)]
        if args.first_only:
            command.append("--first-only")
        if args.inherit_from:
            if not args.inherit_from.replace("_", "").replace("-", "").isalnum():
                raise SystemExit("Invalid inherited tag")
            command.extend(["--inherit-from", args.inherit_from])
        if args.generation_from:
            if not args.generation_from.replace("_", "").replace("-", "").isalnum():
                raise SystemExit("Invalid generation-cache tag")
            command.extend(["--generation-from", args.generation_from])
        with (folder / "launcher.log").open("wb") as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True)
        print(json.dumps({"pid": process.pid, "tag": args.tag, "gpu": args.gpu, "output": str(folder)}, indent=2))
    elif args.command == "run":
        run(args, folder)
    elif args.command in ("status", "watch"):
        while True:
            status(folder)
            if args.command == "status":
                break
            try:
                time.sleep(5)
            except KeyboardInterrupt:
                break
    else:
        runtime = json.loads((folder / "runtime.json").read_text())
        if alive(runtime):
            os.kill(runtime["pid"], signal.SIGTERM)
            print("Stop requested; this run's model and containers will be released.")
        else:
            print("Queue has already exited.")
