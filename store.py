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
        default = Path(os.getenv("DATA_DIR", ".")) / "data.json"  # Bothost даёт постоянную папку в DATA_DIR
        self.path = Path(path or os.getenv("DATA_PATH") or default)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = {}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        for k in ("codes", "chats", "users", "life"):
            self.data.setdefault(k, {})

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

    # ---- люди и симпатия ----
    def user(self, uid: int, name: str | None = None) -> dict:
        u = self.data["users"].setdefault(str(uid), {"name": name or "кто-то", "aff": 0})
        if name:
            u["name"] = name
        return u

    def add_aff(self, uid: int, delta: int, day: str | None = None, cap: int | None = None) -> int:
        """Меняет симпатию. Если задан cap — плюс за день не больше cap (минусы без лимита)."""
        u = self.user(uid)
        if cap is not None and delta > 0 and day:
            if u.get("aff_day") != day:
                u["aff_day"], u["aff_today"] = day, 0
            delta = max(0, min(delta, cap - u["aff_today"]))
            u["aff_today"] += delta
        u["aff"] = u.get("aff", 0) + delta
        self.save()
        return delta

    def remember_member(self, chat_id: int, uid: int) -> None:
        c = self.chat(chat_id)
        if c is None:
            return
        members = c.setdefault("members", [])
        if uid not in members:
            members.append(uid)
            self.save()

    def top(self, chat_id: int, n: int = 10) -> list[tuple[str, int]]:
        c = self.chat(chat_id) or {}
        rows = []
        for uid in c.get("members", []):
            u = self.data["users"].get(str(uid))
            if u:
                rows.append((u["name"], u.get("aff", 0)))
        return sorted(rows, key=lambda x: -x[1])[:n]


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
