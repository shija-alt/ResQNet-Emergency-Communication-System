"""Mesh sender settings from backend/mesh_sender.env (git-ignored) or environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from ..bridge.config import read_env_file  # reuse, bridge unchanged

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = BACKEND_DIR / "mesh_sender.env"
DEFAULT_DATA_DIR = BACKEND_DIR / "mesh_sender_data"


class ConfigError(RuntimeError):
    pass


@dataclass
class SenderConfig:
    project_id: str = ""
    api_key: str = ""
    email: str = ""
    password: str = field(default="", repr=False)
    node4_url: str = "http://192.168.4.1"
    interval: float = 2.0           # seconds between cycles (Node 4 reply tracking)
    discover_interval: float = 5.0  # seconds between Firestore checks
    min_gap: float = 1.5            # seconds between two POSTs to Node 4
    node4_timeout: float = 6.0
    firestore_timeout: float = 15.0
    db_path: str = str(DEFAULT_DATA_DIR / "sender_queue.db")
    log_path: str = str(DEFAULT_DATA_DIR / "mesh_sender.log")
    firestore_base_url: str = "https://firestore.googleapis.com/v1"
    identity_url: str = "https://identitytoolkit.googleapis.com/v1"
    token_url: str = "https://securetoken.googleapis.com/v1"
    use_proxy_for_firebase: bool = True

    def missing(self) -> list[str]:
        names = {"project_id": "RESQNET_FIREBASE_PROJECT_ID", "api_key": "RESQNET_FIREBASE_API_KEY",
                 "email": "RESQNET_SENDER_EMAIL", "password": "RESQNET_SENDER_PASSWORD"}
        return [env for attr, env in names.items() if not getattr(self, attr)]


ENV_MAP = {
    "RESQNET_FIREBASE_PROJECT_ID": ("project_id", str),
    "RESQNET_FIREBASE_API_KEY": ("api_key", str),
    "RESQNET_SENDER_EMAIL": ("email", str),
    "RESQNET_SENDER_PASSWORD": ("password", str),
    "RESQNET_NODE4_URL": ("node4_url", str),
    "RESQNET_SENDER_INTERVAL": ("interval", float),
    "RESQNET_SENDER_DISCOVER": ("discover_interval", float),
    "RESQNET_SENDER_MIN_GAP": ("min_gap", float),
    "RESQNET_SENDER_DB": ("db_path", str),
    "RESQNET_SENDER_LOG": ("log_path", str),
}


def load_config(env_file: str | os.PathLike | None = None, environ=None) -> SenderConfig:
    environ = os.environ if environ is None else environ
    values = read_env_file(Path(env_file) if env_file else DEFAULT_ENV_FILE)
    values.update({k: v for k, v in environ.items() if k in ENV_MAP or k.endswith("EMULATOR_HOST")})
    cfg = SenderConfig()
    for env_name, (attr, conv) in ENV_MAP.items():
        if values.get(env_name, "") != "":
            try:
                setattr(cfg, attr, conv(values[env_name]))
            except ValueError:
                raise ConfigError(f"{env_name} has an invalid value") from None
    fs_emu = values.get("FIRESTORE_EMULATOR_HOST", "").strip()
    if fs_emu:  # local emulators for testing only
        cfg.firestore_base_url = f"http://{fs_emu}/v1"
        cfg.use_proxy_for_firebase = False
    auth_emu = values.get("FIREBASE_AUTH_EMULATOR_HOST", "").strip()
    if auth_emu:
        cfg.identity_url = f"http://{auth_emu}/identitytoolkit.googleapis.com/v1"
        cfg.token_url = f"http://{auth_emu}/securetoken.googleapis.com/v1"
    for attr in ("db_path", "log_path"):
        p = Path(getattr(cfg, attr))
        if not p.is_absolute():
            setattr(cfg, attr, str(BACKEND_DIR / p))
    if cfg.min_gap < 0.5:
        raise ConfigError("RESQNET_SENDER_MIN_GAP must be at least 0.5 s (Node 4 is single-threaded)")
    return cfg
