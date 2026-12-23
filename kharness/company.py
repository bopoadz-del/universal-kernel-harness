"""Start a company from nothing: its config, an empty data folder and its first admin.

The models come from ``templates/harness.json``: every hosted provider the harness is priced for. A model whose
provider has no API key is skipped, so one key is enough. Nothing about any company is in the package.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ConfigError, parse_config
from .people import hash_token, new_token
from .state import atomic_write_text
from .types import DATA_CLASSES

TEMPLATE = Path(__file__).parent / "templates" / "harness.json"
LOCAL_URL = "http://localhost:11434/v1"
SCOPE = "Work questions about the company's own files, formulas and kernels."


def with_local_model(cfg: dict[str, Any], model: str, base_url: str) -> dict[str, Any]:
    """Add a model on the company's own machines. It may read every data class, and serves what no other model may."""
    return cfg | {
        "providers": [*cfg["providers"], {"name": "local", "kind": "openai_compat", "base_url": base_url}],
        "allowed_providers": [*cfg["allowed_providers"], "local"],
        "models": [
            *cfg["models"],
            {"name": "local", "provider": "local", "model": model, "data_classes": list(DATA_CLASSES)},
        ],
        "roles": {role: [*names, "local"] for role, names in cfg["roles"].items()},
    }


def start_company(
    folder: Path,
    name: str,
    scope: str = SCOPE,
    admin: str = "admin",
    local_model: str | None = None,
    local_url: str = LOCAL_URL,
    token_env: str | None = None,
) -> tuple[Path, str | None]:
    """Write a new company's folder. Returns the config's path and the admin's token, which is kept nowhere.

    With `token_env` no token is made: the sha256 of the admin's token is read from that variable at every start.
    """
    folder = Path(folder)
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise ConfigError(f"{folder} is not an empty folder; nothing was written")
    token = None if token_env else new_token()
    key = {"token_sha256": hash_token(token)} if token else {"token_sha256_env": token_env}
    models: dict[str, Any] = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    if local_model:
        models = with_local_model(models, local_model, local_url)
    cfg = {
        "enterprise_name": name,
        "scope": scope,
        "data_dir": "data",
        "state_dir": "state",
        **models,
        "users": [{"id": admin, "admin": True, **key}],
    }
    parse_config(cfg)  # a bad name, id or address is refused before anything is written
    for sub in ("files", "kernels/domain", "kernels/enterprise"):
        (folder / "data" / sub).mkdir(parents=True, exist_ok=True)
    atomic_write_text(folder / "data" / "permissions.json", "{}\n")
    atomic_write_text(folder / "data" / "formulas.json", "[]\n")
    path = folder / "harness.json"
    atomic_write_text(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return path, token
