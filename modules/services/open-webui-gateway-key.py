"""Set the stored API key of one Open WebUI connection to a secret file's value.

Usage: open-webui-gateway-key.py DATABASE BASE_URL KEY_FILE

Only connections to BASE_URL change. A missing database or an unset
connection list is a new store, which Open WebUI seeds from its environment.
"""

import json
import sqlite3
import sys
import time
from pathlib import Path


def main(database: str, base_url: str, key_file: str) -> None:
    key = Path(key_file).read_text().strip()
    if not Path(database).exists():
        return
    connection = sqlite3.connect(database, timeout=30)
    try:
        with connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'config'"
            ).fetchone():
                return
            stored = {
                name: json.loads(value)
                for name, value in connection.execute(
                    "SELECT key, value FROM config"
                    " WHERE key IN ('openai.api_base_urls', 'openai.api_keys')"
                )
            }
            urls = stored.get("openai.api_base_urls") or []
            keys = list(stored.get("openai.api_keys") or [])
            keys += [""] * (len(urls) - len(keys))
            updated = [
                key
                if index < len(urls) and urls[index].rstrip("/") == base_url
                else old
                for index, old in enumerate(keys)
            ]
            if updated == keys or "openai.api_keys" not in stored:
                return
            connection.execute(
                "UPDATE config SET value = ?, updated_at = ? WHERE key = 'openai.api_keys'",
                (json.dumps(updated), int(time.time())),
            )
    finally:
        connection.close()


if __name__ == "__main__":
    main(*sys.argv[1:])
