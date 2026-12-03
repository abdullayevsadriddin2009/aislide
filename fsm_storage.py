"""FSM holatini SQLite'da saqlaydigan aiogram storage.

Muammo: webhook rejimida sayt jarayoni bo'sh turganda yoki xotira limitiga
urilganda qayta ishga tushadi. `MemoryStorage` bilan birga barcha
«qaysi bosqichda turibdi» ma'lumotlari yo'qoladi va foydalanuvchi tugma
bossada hech narsa bo'lmaydi (masalan, slayd sonini tanlagandan keyin dizayn
tanlash chiqmaydi). Shu sababli holat bazada saqlanadi.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "data", "fsm_storage.db")


class SQLiteStorage(BaseStorage):
    """`BaseStorage` ning SQLite'dagi sodda, jarayon qayta tiklansa ham saqlanadigan varianti."""

    def __init__(self, path: str = DB_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS fsm ("
            "bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
            "dest TEXT NOT NULL, state TEXT, data TEXT, updated_at REAL,"
            "PRIMARY KEY (bot_id, chat_id, user_id, dest))")
        self._conn.commit()

    # -- yordamchilar -------------------------------------------------
    @staticmethod
    def _key(key: StorageKey):
        # aiogram versiyalari StorageKey tarkibini o'zgartiradi: mavjud
        # qo'shimcha maydonlardan barqaror kalit yasaymiz.
        dest = ":".join(str(getattr(key, name, "") or "") for name in (
            "thread_id", "business_connection_id", "destiny", "is_guest"))
        return (int(key.bot_id), int(key.chat_id), int(key.user_id), dest)

    def _row(self, key: StorageKey):
        with self._lock:
            return self._conn.execute(
                "SELECT state, data FROM fsm WHERE bot_id=? AND chat_id=? AND user_id=? AND dest=?",
                self._key(key)).fetchone()

    # -- BaseStorage ---------------------------------------------------
    async def set_state(self, key: StorageKey, state=None) -> None:
        value = state.state if isinstance(state, State) else (state or None)
        with self._lock:
            self._conn.execute(
                "INSERT INTO fsm(bot_id,chat_id,user_id,dest,state,data,updated_at)"
                " VALUES(?,?,?,?,?,'{}',?)"
                " ON CONFLICT(bot_id,chat_id,user_id,dest) DO UPDATE SET state=excluded.state,"
                " updated_at=excluded.updated_at",
                (*self._key(key), str(value) if value else None, time.time()))
            self._conn.commit()

    async def get_state(self, key: StorageKey):
        row = self._row(key)
        return (row[0] or None) if row else None

    async def set_data(self, key: StorageKey, data: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO fsm(bot_id,chat_id,user_id,dest,state,data,updated_at)"
                " VALUES(?,?,?,?,NULL,?,?)"
                " ON CONFLICT(bot_id,chat_id,user_id,dest) DO UPDATE SET data=excluded.data,"
                " updated_at=excluded.updated_at",
                (*self._key(key), json.dumps(data or {}, ensure_ascii=False), time.time()))
            self._conn.commit()

    async def get_data(self, key: StorageKey) -> dict:
        row = self._row(key)
        if not row or not row[1]:
            return {}
        try:
            return json.loads(row[1])
        except (TypeError, ValueError):
            return {}

    async def update_data(self, key: StorageKey, data: dict) -> dict:
        current = await self.get_data(key)
        current.update(data or {})
        await self.set_data(key, current)
        return current

    async def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # Eski aiogram versiyalarida chaqirilishi mumkin
    async def get_value(self, key: StorageKey):
        return await self.get_state(key)

    async def set_value(self, key: StorageKey, value) -> None:
        await self.set_state(key, value)

    def cleanup(self, days: int = 14) -> int:
        """Eskirgan holatlarni o'chiradi (kunlik cron uchun)."""
        cut = time.time() - days * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM fsm WHERE updated_at < ?", (cut,))
            self._conn.commit()
            return cur.rowcount
