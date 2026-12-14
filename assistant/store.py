"""Small JSON files under data/: private permissions, atomic writes."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional


def ensure_private_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def append_private_line(path: Path, line: str) -> None:
    """Append one line to a file that only the current user can read."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as stream:
        stream.write(line + "\n")


class JsonFile:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def read(self, default: Any) -> Any:
        """Missing or damaged files give the default; so does an unexpected top-level type."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        return data if isinstance(data, type(default)) else default

    def write(self, data: Any) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(temporary, self.path)


class HistoryStore:
    """Conversation history, separate for every "{connection_id}:{chat_id}" key."""

    def __init__(self, path: Path, limit: int) -> None:
        self._file = JsonFile(path)
        self._limit = limit
        self._chats: Dict[str, List[Dict[str, Any]]] = self._file.read({})

    def get(self, key: str) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._chats.get(key, [])]

    def add(
        self, key: str, *, role: str, name: str, text: str, lang: Optional[str], ts: float
    ) -> None:
        items = self._chats.setdefault(key, [])
        items.append({"role": role, "name": name, "text": text, "lang": lang, "ts": ts})
        del items[: -self._limit]
        self._file.write(self._chats)

    def last_language(self, key: str) -> Optional[str]:
        """Language the other person used last in this chat."""
        for item in reversed(self._chats.get(key, [])):
            if item["role"] == "other" and item.get("lang"):
                return item["lang"]
        return None

    def chat_count(self) -> int:
        return len(self._chats)


class SeenMessages:
    """Remembers processed messages, across restarts too."""

    def __init__(self, path: Path, capacity: int = 5000) -> None:
        self._file = JsonFile(path)
        self._capacity = capacity
        self._keys: "OrderedDict[str, None]" = OrderedDict.fromkeys(self._file.read([]))

    def first_time(self, key: str) -> bool:
        if key in self._keys:
            return False
        self._keys[key] = None
        while len(self._keys) > self._capacity:
            self._keys.popitem(last=False)
        self._file.write(list(self._keys))
        return True


class RuntimeState:
    """The pause flag and usage-limit deadline; both survive restarts."""

    def __init__(self, path: Path) -> None:
        self._file = JsonFile(path)
        data = self._file.read({})
        self._paused = bool(data.get("paused", False))
        limit = data.get("limit_until", 0)
        self._limit_until = float(limit) if isinstance(limit, (int, float)) else 0.0

    def _save(self) -> None:
        self._file.write({"paused": self._paused, "limit_until": self._limit_until})

    @property
    def paused(self) -> bool:
        return self._paused

    @paused.setter
    def paused(self, value: bool) -> None:
        self._paused = value
        self._save()

    @property
    def limit_until(self) -> float:
        return self._limit_until

    @limit_until.setter
    def limit_until(self, value: float) -> None:
        self._limit_until = value
        self._save()
