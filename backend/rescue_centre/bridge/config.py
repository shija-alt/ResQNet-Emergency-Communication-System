"""Bridge configuration from backend/bridge.env (git-ignored) or environment.

Environment variables win over the file. See backend/bridge.env.example.
Secrets (password) are never printed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = BACKEND_DIR / "bridge.env"
DEFAULT_DATA_DIR = BACKEND_DIR / "bridge_data"


class ConfigError(RuntimeError):
    pass


@dataclass
class BridgeConfig:
    project_id: str = ""
    api_key: str = ""
    email: str = ""
    password: str = field(default="", repr=False)
    node4_url: str = "http://192.168.4.1"
    poll_interval: float = 2.0
    node4_timeout: float = 5.0
    firestore_timeout: float = 15.0
    db_path: str = str(DEFAULT_DATA_DIR / "bridge_queue.db")
    log_path: str = str(DEFAULT_DATA_DIR / "bridge.log")
    status_port: int = 8765
    node_status_interval: float = 30.0
    firestore_base_url: str = "https://firestore.googleapis.com/v1"
    identity_url: str = "https://identitytoolkit.googleapis.com/v1"
    token_url: str = "https://securetoken.googleapis.com/v1"
    use_proxy_for_firebase: bool = True

    def missing(self) -> list[str]:
        names = {"project_id": "RESQNET_FIREBASE_PROJECT_ID", "api_key": "RESQNET_FIREBASE_API_KEY",
                 "email": "RESQNET_BRIDGE_EMAIL", "password": "RESQNET_BRIDGE_PASSWORD"}
        return [env for attr, env in names.items() if not getattr(self, attr)]

    def describe(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in fields(self)}
        d["password"] = "(set)" if self.password else "(NOT SET)"
        d["api_key"] = "(set)" if self.api_key else "(NOT SET)"
        return d


ENV_MAP = {
    "RESQNET_FIREBASE_PROJECT_ID": ("project_id", str),
    "RESQNET_FIREBASE_API_KEY": ("api_key", str),
    "RESQNET_BRIDGE_EMAIL": ("email", str),
    "RESQNET_BRIDGE_PASSWORD": ("password", str),
    "RESQNET_NODE4_URL": ("node4_url", str),
    "RESQNET_POLL_INTERVAL": ("poll_interval", float),
    "RESQNET_NODE4_TIMEOUT": ("node4_timeout", float),
    "RESQNET_FIRESTORE_TIMEOUT": ("firestore_timeout", float),
    "RESQNET_BRIDGE_DB": ("db_path", str),
    "RESQNET_BRIDGE_LOG": ("log_path", str),
    "RESQNET_STATUS_PORT": ("status_port", int),
    "RESQNET_NODE_STATUS_INTERVAL": ("node_status_interval", float),
}


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def load_config(env_file: str | os.PathLike | None = None, environ=None) -> BridgeConfig:
    environ = os.environ if environ is None else environ
    path = Path(env_file) if env_file else DEFAULT_ENV_FILE
    values = read_env_file(path)
    values.update({k: v for k, v in environ.items() if k in ENV_MAP or k.endswith("EMULATOR_HOST")})

    cfg = BridgeConfig()
    for env_name, (attr, conv) in ENV_MAP.items():
        if values.get(env_name, "") != "":
            try:
                setattr(cfg, attr, conv(values[env_name]))
            except ValueError:
                raise ConfigError(f"{env_name} has an invalid value") from None

    # Optional: local Firebase emulators (testing only, never the real project).
    fs_emu = values.get("FIRESTORE_EMULATOR_HOST", "").strip()
    if fs_emu:
        cfg.firestore_base_url = f"http://{fs_emu}/v1"
        cfg.use_proxy_for_firebase = False
    auth_emu = values.get("FIREBASE_AUTH_EMULATOR_HOST", "").strip()
    if auth_emu:
        cfg.identity_url = f"http://{auth_emu}/identitytoolkit.googleapis.com/v1"
        cfg.token_url = f"http://{auth_emu}/securetoken.googleapis.com/v1"

    # Relative paths are relative to backend/, wherever the bridge is started from.
    for attr in ("db_path", "log_path"):
        p = Path(getattr(cfg, attr))
        if not p.is_absolute():
            setattr(cfg, attr, str(BACKEND_DIR / p))

    if cfg.poll_interval < 0.5:
        raise ConfigError("RESQNET_POLL_INTERVAL must be at least 0.5 seconds")
    return cfg
