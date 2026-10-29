"""JSON-хранилище: коды активации и активированные чаты."""
import json
import os
import re
import secrets
import tempfile
import time
from collections import deque
from pathlib import Path

# без похожих символов (0/O, 1/I)
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"\b[A-Z0-9]{4}(?:-[A-Z0-9]{4}){3}\b")


def find_code(text: str) -> str | None:
    m = CODE_RE.search((text or "").upper())
    return m.group(0) if m else None


def make_code() -> str:
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(4))


class Store:
    def __init__(self, path: str | None = None):
        self.path = Path(path or os.getenv("DATA_PATH", "data.json"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = {"codes": {}, "chats": {}}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            self.data.setdefault("codes", {})
            self.data.setdefault("chats", {})

    def save(self) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---- коды ----
    def gen_codes(self, n: int) -> list[str]:
        out = []
        while len(out) < n:
            c = make_code()
            if c in self.data["codes"]:
                continue
            self.data["codes"][c] = {"used": False, "chat_id": None, "user_id": None, "used_at": None}
            out.append(c)
        self.save()
        return out

    def stats(self) -> tuple[int, int, int]:
        codes = self.data["codes"]
        used = sum(1 for c in codes.values() if c["used"])
        return len(codes), used, len(codes) - used

    def use_code(self, code: str, chat_id: int, title: str, ctype: str, user_id: int | None) -> bool:
        c = self.data["codes"].get(code)
        if not c or c["used"]:
            return False
        c.update(used=True, chat_id=chat_id, user_id=user_id, used_at=int(time.time()))
        self.data["chats"][str(chat_id)] = {
            "title": title,
            "type": ctype,
            "code": code,
            "activated_at": int(time.time()),
            "last_proactive": 0,
            "proactive_date": "",
            "proactive_n": 0,
        }
        self.save()
        return True

    # ---- чаты ----
    def is_active(self, chat_id: int) -> bool:
        return str(chat_id) in self.data["chats"]

    def chat(self, chat_id: int) -> dict | None:
        return self.data["chats"].get(str(chat_id))

    def deactivate(self, chat_id: int) -> None:
        self.data["chats"].pop(str(chat_id), None)
        self.save()


class ChatHist(deque):
    """Последние сообщения чата; каждое добавление помечает память «грязной»."""

    def __init__(self, items=(), maxlen=None, owner=None, cid=0):
        super().__init__(items, maxlen=maxlen)
        self.owner, self.cid = owner, cid

    def append(self, item):
        role, text = item
        super().append((role, text[:800]))
        if self.owner:
            self.owner.touch(self.cid)


class Memory:
    """История и заметки по чатам в одном JSON-файле (memory.json)."""

    def __init__(self, path: str, limit: int = 40):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.limit = limit
        self.hist: dict[int, ChatHist] = {}
        self.notes: dict[int, str] = {}
        self.fresh: dict[int, int] = {}  # сообщений с прошлого обновления заметок
        self.dirty = False
        raw = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:  # битый файл не должен ронять бота
                self.path.rename(self.path.with_suffix(".bad"))
        for cid_s, d in raw.items():
            cid = int(cid_s)
            items = [(r, c) for r, c in d.get("history", [])][-limit:]
            self.hist[cid] = ChatHist(items, limit, self, cid)
            self.notes[cid] = d.get("notes", "")
            self.fresh[cid] = d.get("fresh", 0)

    def __getitem__(self, cid: int) -> ChatHist:
        h = self.hist.get(cid)
        if h is None:
            h = self.hist[cid] = ChatHist((), self.limit, self, cid)
        return h

    def touch(self, cid: int) -> None:
        self.fresh[cid] = self.fresh.get(cid, 0) + 1
        self.dirty = True

    def set_notes(self, cid: int, text: str) -> None:
        self.notes[cid] = text
        self.fresh[cid] = 0
        self.dirty = True

    def forget(self, cid: int) -> None:
        self.hist.pop(cid, None)
        self.notes.pop(cid, None)
        self.fresh.pop(cid, None)
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.dirty = False
        out = {
            str(cid): {
                "history": [list(x) for x in self.hist.get(cid, [])],
                "notes": self.notes.get(cid, ""),
                "fresh": self.fresh.get(cid, 0),
            }
            for cid in set(self.hist) | set(self.notes)
        }
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        os.replace(tmp, self.path)
