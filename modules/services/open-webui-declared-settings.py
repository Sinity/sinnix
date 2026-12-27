"""Carry the settings that Sinnix declares into Open WebUI's stored configuration.

Usage: open-webui-declared-settings.py DATABASE BASE_URL KEY_FILE SETTINGS_FILE

Connections to BASE_URL get KEY_FILE's key, and stored rows named in the JSON
SETTINGS_FILE get its values. Every other row stays as it is. A missing
database or row is new, and Open WebUI seeds it from its environment.
"""

import json
import sqlite3
import sys
import time
from pathlib import Path

URLS, KEYS = "openai.api_base_urls", "openai.api_keys"


def main(database: str, base_url: str, key_file: str, settings_file: str) -> None:
    key = Path(key_file).read_text().strip()
    wanted = json.loads(Path(settings_file).read_text())
    if not Path(database).exists():
        return
    connection = sqlite3.connect(database, timeout=30)
    try:
        with connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'config'"
            ).fetchone():
                return
            names = [URLS, KEYS, *wanted]
            stored = {
                name: json.loads(value)
                for name, value in connection.execute(
                    "SELECT key, value FROM config WHERE key IN"
                    f" ({', '.join('?' * len(names))})",
                    names,
                )
            }
            urls = stored.get(URLS) or []
            keys = list(stored.get(KEYS) or [])
            keys += [""] * (len(urls) - len(keys))
            wanted[KEYS] = [
                key
                if index < len(urls) and urls[index].rstrip("/") == base_url
                else old
                for index, old in enumerate(keys)
            ]
            for name, value in wanted.items():
                if name not in stored or stored[name] == value:
                    continue
                if name == KEYS and value == keys:
                    continue
                connection.execute(
                    "UPDATE config SET value = ?, updated_at = ? WHERE key = ?",
                    (json.dumps(value), int(time.time()), name),
                )
    finally:
        connection.close()


if __name__ == "__main__":
    main(*sys.argv[1:])
