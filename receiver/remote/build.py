#!/usr/bin/env python3
"""Context: Build the private remote service for Linux, including on a Mac."""
import argparse
import glob
import hashlib
import json
import os
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent


def build(arch, version):
    output = HERE / "out" / arch
    output.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GOOS="linux", GOARCH={"arm64": "arm64", "armhf": "arm"}[arch],
               CGO_ENABLED="0", GOTOOLCHAIN="go1.27.3")
    if arch == "armhf":
        env["GOARM"] = "7"
    target = output / "airbear-remote"
    subprocess.run(["go", "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
                    "-ldflags", f"-s -w -buildid= -X main.version={version}", "-o", str(target), "."],
                   cwd=HERE, env=env, check=True)
    # Install license notices for the dependencies linked into the Linux executable.
    dependencies = subprocess.check_output(["go", "list", "-mod=readonly", "-deps", "-json", "."], cwd=HERE, env=env, text=True)
    decoder = json.JSONDecoder()
    modules = {}
    while dependencies.strip():
        item, end = decoder.raw_decode(dependencies.lstrip())
        dependencies = dependencies.lstrip()[end:]
        module = item.get("Module", {})
        if module.get("Dir") and module.get("Path") != "acgao.com/airbear/remote":
            modules[module["Path"]] = module["Dir"]
    goroot = subprocess.check_output(["go", "env", "GOROOT"], cwd=HERE, env=env, text=True).strip()
    notices = ["Go runtime: LICENSE\n\n" + (Path(goroot) / "LICENSE").read_text()]
    for name, directory in sorted(modules.items()):
        for path in sorted(glob.glob(str(Path(directory) / "*"))):
            p = Path(path)
            if p.is_file() and p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                notices.append(f"\n{name}: {p.name}\n\n" + p.read_text(errors="replace"))
    (output / "licenses.txt").write_text("".join(notices))
    print(f"{arch}: airbear-remote {hashlib.sha256(target.read_bytes()).hexdigest()}")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--arch", choices=["arm64", "armhf"], default="arm64")
    parser.add_argument("--version", default="1.13.0")
    args = parser.parse_args()
    build(args.arch, args.version)
