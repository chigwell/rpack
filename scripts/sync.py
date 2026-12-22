"""Prepare the npm source bundle and synchronize package documentation."""
import json
from pathlib import Path
import shutil
import tomllib

root = Path(__file__).resolve().parents[1]
cargo = root / "cargo"
version = tomllib.loads((cargo / "Cargo.toml").read_text())["package"]["version"]
assert json.loads((root / "npm/package.json").read_text())["version"] == version
assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == version
for folder in (cargo, root / "npm"):
    for name in ("README.md", "LICENSE"):
        shutil.copyfile(root / name, folder / name)
target = root / "npm/cargo"
(target / "src").mkdir(parents=True, exist_ok=True)
for file in (target / "src").glob("*.rs"):
    if not (cargo / "src" / file.name).exists():
        file.unlink()
for file in [cargo / name for name in ("Cargo.toml", "Cargo.lock", "README.md", "LICENSE")] + list((cargo / "src").glob("*.rs")):
    shutil.copyfile(file, target / file.relative_to(cargo))
