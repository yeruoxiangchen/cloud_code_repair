"""Run the upstream OpenCode server with a single workspace on Linux."""

import argparse
import os
from pathlib import Path
import pwd
import shutil


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--password-file", required=True, type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--socket-dir", type=Path)
    parser.add_argument("--model-socket", type=Path)
    parser.add_argument("--checks-dir", type=Path)
    parser.add_argument("--read-policy", choices=("legacy", "bounded", "related"), default="legacy")
    args = parser.parse_args()
    if not ((args.socket_dir and args.model_socket and not args.port)
            or (args.port and not args.socket_dir and not args.model_socket)):
        parser.error("choose a TCP port or both private socket paths")

    state = args.state_dir.resolve()
    for name in ("share", "config", "state", "cache", "tmp"):
        (state / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    user = pwd.getpwuid(os.getuid())
    command = [
        "bwrap", "--die-with-parent", "--new-session", "--unshare-pid",
        "--unshare-ipc", "--unshare-uts", "--proc", "/proc", "--dev", "/dev",
        "--dir", user.pw_dir, "--dir", "/etc", "--dir", "/tools", "--dir", "/settings",
    ]
    for item in ("/usr", "/bin", "/lib", "/lib64", "/etc/passwd", "/etc/group",
                 "/etc/hosts", "/etc/resolv.conf", "/etc/ssl", "/etc/nsswitch.conf"):
        if Path(item).exists():
            command.extend(["--ro-bind", item, item])
    command.extend(["--ro-bind", str(args.binary.resolve()), "/tools/opencode"])
    rg = shutil.which("rg")
    if rg:
        command.extend(["--ro-bind", rg, "/tools/rg"])
    command.extend([
        "--bind", str(state), "/state", "--bind", str(state / "tmp"), "/tmp",
        "--ro-bind", str(args.config.resolve()), "/settings/opencode.json",
        "--bind", str(args.workspace.resolve()), "/work", "--chdir", "/work",
    ])
    if args.checks_dir:
        command.extend(["--ro-bind", str(args.checks_dir.resolve()), "/checks"])
    if args.socket_dir:
        command += ["--unshare-net", "--cap-drop", "ALL",
                    "--ro-bind", str(Path(__file__).with_name("repair_tools.mjs").resolve()), "/tools/repair_tools.mjs",
                    "--ro-bind", str(args.workspace.resolve() / ".git"), "/work/.git",
                    "--ro-bind", str(args.model_socket.resolve()), "/model.sock",
                    "--bind", str(args.socket_dir.resolve()), "/bridge",
                    "--ro-bind", str(Path(__file__).with_name("sandbox_links.py").resolve()), "/tools/links.py",
                    "/usr/bin/python3", "-I", "-B", "/tools/links.py"]
    else:
        command += ["/tools/opencode", "serve", "--hostname", "127.0.0.1",
                    "--port", str(args.port), "--print-logs"]
    environment = {
        "HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name,
        "PATH": "/tools:/usr/local/bin:/usr/bin:/bin", "SHELL": "/bin/bash",
        "TMPDIR": "/tmp", "XDG_DATA_HOME": "/state/share", "XDG_STATE_HOME": "/state/state",
        "XDG_CONFIG_HOME": "/state/config", "XDG_CACHE_HOME": "/state/cache",
        "TORCH_HOME": "/state/cache/torch", "HF_HOME": "/state/cache/huggingface",
        "HF_HUB_CACHE": "/state/cache/huggingface/hub", "MPLCONFIGDIR": "/state/cache/matplotlib",
        "TORCH_EXTENSIONS_DIR": "/state/cache/torch-extensions",
        "OPENCODE_SERVER_PASSWORD": args.password_file.read_text().strip(),
        "OPENCODE_CONFIG": "/settings/opencode.json", "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if args.socket_dir:
        environment["PYTHONPATH"] = "/work/src:/work"
        environment["REPAIR_READ_POLICY"] = args.read_policy
    os.execve(shutil.which("bwrap") or "/usr/bin/bwrap", command, environment)


if __name__ == "__main__":
    main()
