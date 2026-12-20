"""Settings changed on the board itself (menu), kept across restarts in .settings.json
in the repo root (git-ignored)."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_FILE = os.path.join(_REPO_ROOT, '.settings.json')


def load_settings() -> Dict[str, Any]:
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    except OSError as e:
        print(f"[settings] cannot read {SETTINGS_FILE}: {e}", file=sys.stderr)
        return {}


def save_setting(key: str, value: Any) -> None:
    data = load_settings()
    data[key] = value
    try:
        tmp = SETTINGS_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, SETTINGS_FILE)
    except OSError as e:
        print(f"[settings] cannot save {SETTINGS_FILE}: {e}", file=sys.stderr)
