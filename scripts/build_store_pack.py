"""Make the Store pack: a folder that holds everything the product's image is built from.

    python scripts/build_store_pack.py --out dist/store

writes ``dist/store/kernel_harness``: the files of ``store/kernel_harness`` with this version in the manifest, the
wheel, its hash and the runtime lock. Copy that folder into the Store's ``block_store/packs``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "store" / "kernel_harness"


def build(out: Path) -> Path:
    pack = out / SOURCE.name
    if pack.exists():
        raise SystemExit(f"{pack} already exists; give another --out or move it away")
    shutil.copytree(SOURCE, pack, ignore=shutil.ignore_patterns("__pycache__"))
    with tempfile.TemporaryDirectory() as tmp:  # in the checkout, setuptools would pack what an older build left there
        source = Path(tmp) / "source"
        shutil.copytree(ROOT / "kharness", source / "kharness", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copy2(ROOT / name, source)
        wheel_command = [sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", "--no-build-isolation"]
        subprocess.run([*wheel_command, "-w", pack, source], check=True)
    [wheel] = pack.glob("*.whl")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    (pack / "wheel.lock").write_text(f"kharness @ file:///build/{wheel.name} --hash=sha256:{digest}\n")
    shutil.copy2(ROOT / "requirements.lock", pack)
    shutil.copy2(ROOT / "LICENSE", pack)
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = wheel.name.split("-")[1]
    (pack / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return pack


def main() -> None:
    p = argparse.ArgumentParser(description="make the Store pack folder")
    p.add_argument("--out", type=Path, default=ROOT / "dist" / "store")
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    print(build(args.out))


if __name__ == "__main__":
    main()
