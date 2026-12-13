from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Any

import aiosqlite

from config import DEFAULT_PETS, RARITY_META


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._init_schema()
        await self._seed_defaults()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def _init_schema(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                rarity TEXT NOT NULL,
                rarity_order INTEGER NOT NULL DEFAULT 1,
                price INTEGER NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 1,
                media_type TEXT,
                media_file_id TEXT,
                local_media_path TEXT
            );

            CREATE TABLE IF NOT EXISTS pet_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pet_id INTEGER NOT NULL,
                url TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                reserved_by INTEGER,
                reserved_until INTEGER,
                order_id INTEGER,
                created_at INTEGER NOT NULL,
                FOREIGN KEY (pet_id) REFERENCES pets(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_pet_links_pet_status
                ON pet_links(pet_id, status);

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                pet_id INTEGER NOT NULL,
                link_id INTEGER,
                amount INTEGER NOT NULL,
                items_summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                platega_tx_id TEXT,
                payment_url TEXT,
                created_at INTEGER NOT NULL,
                paid_at INTEGER,
                FOREIGN KEY (pet_id) REFERENCES pets(id),
                FOREIGN KEY (link_id) REFERENCES pet_links(id)
            );

            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                pet_id INTEGER NOT NULL,
                link_id INTEGER NOT NULL,
                price INTEGER NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (pet_id) REFERENCES pets(id),
                FOREIGN KEY (link_id) REFERENCES pet_links(id)
            );

            CREATE INDEX IF NOT EXISTS idx_orders_status
                ON orders(status);
            CREATE INDEX IF NOT EXISTS idx_order_items_order
                ON order_items(order_id);

            -- Очередь задач проверки ссылок для домашнего агента (RU IP + куки Яндекса).
            CREATE TABLE IF NOT EXISTS yandex_check_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                pet_slug TEXT NOT NULL DEFAULT '',
                pet_name TEXT NOT NULL DEFAULT '',
                cookie TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                agent_id TEXT,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                picked_at INTEGER,
                finished_at INTEGER,
                result_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_yct_status
                ON yandex_check_tasks(status, expires_at);

            -- Известные агенты (последняя связь, счётчики).
            CREATE TABLE IF NOT EXISTS yandex_agents (
                agent_id TEXT PRIMARY KEY,
                hostname TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '',
                last_seen INTEGER NOT NULL,
                last_task_at INTEGER,
                checks INTEGER NOT NULL DEFAULT 0,
                captcha INTEGER NOT NULL DEFAULT 0,
                info_json TEXT
            );
            """
        )
        await self.conn.commit()
        async with self.conn.execute("PRAGMA table_info(orders)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "items_summary" not in cols:
            await self.conn.execute("ALTER TABLE orders ADD COLUMN items_summary TEXT")
            await self.conn.commit()

    async def _seed_defaults(self) -> None:
        for pet in DEFAULT_PETS:
            _, _, rarity_order = RARITY_META[pet["rarity"]]
            await self.conn.execute(
                """
                INSERT OR IGNORE INTO pets (slug, name, rarity, rarity_order, price, sort_order)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    pet["slug"],
                    pet["name"],
                    pet["rarity"],
                    rarity_order,
                    pet["price"],
                    pet["sort_order"],
                ),
            )

        default_settings = {
            "platega_test_mode": "1",
            "sub_check_enabled": "1",
            "link_check_enabled": "1",
            "link_check_strict": "0",
            "link_check_mode": "agent",
            "agent_token": os.getenv("AGENT_TOKEN", "").strip() or secrets.token_hex(16),
            "skip_check_slugs": "dzenni,nudls",
            "yandex_cookie": "",
            "support_contact": "@zverysupport",
            "webapp_url": "",
            "privacy_url": "https://telegra.ph/Politika-konfidencialnosti--ZVERINYJ-MARKET-12-13-2",
            "terms_url": "https://telegra.ph/Polzovatelskoe-soglashenie--ZVERINYJ-MARKET-12-13-2",
        }
        for key, value in default_settings.items():
            await self.conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        await self.conn.commit()

    # ---------- Settings ----------

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()

    async def get_bool_setting(self, key: str, default: bool = False) -> bool:
        val = await self.get_setting(key, "1" if default else "0")
        return val.strip().lower() in {"1", "true", "yes", "on"}

    # ---------- Yandex check agent (домашний агент с российским IP) ----------

    async def create_check_task(
        self,
        url: str,
        pet_slug: str,
        pet_name: str,
        cookie: str,
        ttl_seconds: int = 60,
    ) -> int:
        """Ставит задачу проверки ссылки в очередь для домашнего агента."""
        now = int(time.time())
        await self.cleanup_check_tasks()
        cur = await self.conn.execute(
            """
            INSERT INTO yandex_check_tasks
                (url, pet_slug, pet_name, cookie, status, created_at, expires_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (url, pet_slug, pet_name, cookie, now, now + max(5, int(ttl_seconds))),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def claim_check_task(self, agent_id: str) -> dict[str, Any] | None:
        """Атомарно забирает одну ожидающую задачу для агента.

        Один UPDATE ... WHERE id = (подзапрос) — без явных транзакций, чтобы не
        конфликтовать с другими операциями на общем соединении aiosqlite.
        """
        now = int(time.time())
        cur = await self.conn.execute(
            """
            UPDATE yandex_check_tasks
            SET status = 'running', agent_id = ?, picked_at = ?
            WHERE id = (
                SELECT id FROM yandex_check_tasks
                WHERE status = 'pending' AND expires_at > ?
                ORDER BY id ASC
                LIMIT 1
            )
            """,
            (agent_id, now, now),
        )
        await self.conn.commit()
        if cur.rowcount == 0:
            return None

        async with self.conn.execute(
            """
            SELECT * FROM yandex_check_tasks
            WHERE agent_id = ? AND status = 'running' AND picked_at = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (agent_id, now),
        ) as select_cur:
            row = await select_cur.fetchone()
        return dict(row) if row else None

    async def complete_check_task(self, task_id: int, agent_id: str, result: dict[str, Any]) -> bool:
        now = int(time.time())
        status = str(result.get("status") or "unknown")
        cur = await self.conn.execute(
            """
            UPDATE yandex_check_tasks
            SET status = 'done', agent_id = ?, finished_at = ?, result_json = ?
            WHERE id = ? AND status IN ('pending', 'running')
            """,
            (agent_id, now, json.dumps(result, ensure_ascii=False), int(task_id)),
        )
        await self.conn.execute(
            """
            UPDATE yandex_agents
            SET checks = checks + 1,
                captcha = captcha + ?,
                last_task_at = ?,
                last_seen = ?
            WHERE agent_id = ?
            """,
            (1 if status == "captcha_auth" else 0, now, now, agent_id),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def wait_check_result(
        self,
        task_id: int,
        timeout: float = 15.0,
        poll_interval: float = 0.15,
    ) -> dict[str, Any] | None:
        """Ждёт, пока агент вернёт результат проверки. None — таймаут/задача истекла."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.5, timeout)
        while True:
            async with self.conn.execute(
                "SELECT status, result_json, expires_at FROM yandex_check_tasks WHERE id = ?",
                (int(task_id),),
            ) as cur:
                row = await cur.fetchone()

            if row is None:
                return None
            if row["status"] == "done" and row["result_json"]:
                try:
                    parsed = json.loads(row["result_json"])
                    if isinstance(parsed, dict):
                        return parsed
                except (TypeError, ValueError):
                    return None
            if row["status"] == "expired":
                return None
            if row["status"] in {"pending", "running"} and int(row["expires_at"] or 0) < int(time.time()):
                return None

            if loop.time() >= deadline:
                return None
            await asyncio.sleep(poll_interval)

    async def cleanup_check_tasks(self, keep_seconds: int = 3600) -> None:
        now = int(time.time())
        await self.conn.execute(
            """
            UPDATE yandex_check_tasks
            SET status = 'expired'
            WHERE status IN ('pending', 'running') AND expires_at < ?
            """,
            (now,),
        )
        await self.conn.execute(
            """
            DELETE FROM yandex_check_tasks
            WHERE status IN ('done', 'expired') AND created_at < ?
            """,
            (now - max(300, int(keep_seconds)),),
        )
        await self.conn.commit()

    async def touch_agent(
        self,
        agent_id: str,
        hostname: str = "",
        version: str = "",
        info: dict[str, Any] | None = None,
    ) -> None:
        """Отмечает активность агента (heartbeat)."""
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO yandex_agents (agent_id, hostname, version, last_seen, info_json)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                hostname = excluded.hostname,
                version = excluded.version,
                last_seen = excluded.last_seen,
                info_json = COALESCE(excluded.info_json, yandex_agents.info_json)
            """,
            (
                agent_id,
                hostname[:128],
                version[:32],
                now,
                json.dumps(info, ensure_ascii=False) if info else None,
            ),
        )
        await self.conn.commit()

    async def get_agent_status(self, online_window: int = 50) -> dict[str, Any]:
        """Возвращает статус последнего известного агента."""
        async with self.conn.execute(
            "SELECT * FROM yandex_agents ORDER BY last_seen DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()

        now = int(time.time())
        if not row:
            return {
                "online": False,
                "agent_id": "",
                "hostname": "",
                "version": "",
                "last_seen": 0,
                "seconds_ago": None,
                "checks": 0,
                "captcha": 0,
            }

        data = dict(row)
        last_seen = int(data.get("last_seen") or 0)
        data["online"] = (now - last_seen) <= online_window
        data["seconds_ago"] = max(0, now - last_seen)
        data["checks"] = int(data.get("checks") or 0)
        data["captcha"] = int(data.get("captcha") or 0)
        return data

    # ---------- Pets & Catalog ----------

    async def release_expired_reservations(self) -> list[dict[str, Any]]:
        """Освобождает просроченные резервы и помечает зависшие pending-заказы как expired."""
        now = int(time.time())
        async with self.conn.execute(
            """
            SELECT id, order_id FROM pet_links
            WHERE status = 'reserved' AND reserved_until IS NOT NULL AND reserved_until <= ?
            """,
            (now,),
        ) as cur:
            expired_rows = [dict(r) for r in await cur.fetchall()]

        if not expired_rows:
            return []

        await self.conn.execute(
            """
            UPDATE pet_links
            SET status = 'available', reserved_by = NULL, reserved_until = NULL, order_id = NULL
            WHERE status = 'reserved' AND reserved_until IS NOT NULL AND reserved_until <= ?
            """,
            (now,),
        )

        order_ids = [r["order_id"] for r in expired_rows if r["order_id"] is not None]
        if order_ids:
            placeholders = ",".join("?" for _ in order_ids)
            await self.conn.execute(
                f"UPDATE orders SET status = 'expired' WHERE id IN ({placeholders}) AND status = 'pending'",
                order_ids,
            )

        await self.conn.commit()
        return expired_rows

    async def get_pets_with_stock(self, rarity: str = "all") -> list[dict[str, Any]]:
        """Возвращает зверьков с количеством доступных ссылок.
        Автоматическая сортировка: сначала те, что в наличии (stock > 0), затем по редкости и порядку.
        """
        await self.release_expired_reservations()

        where_clause = ""
        params: list[Any] = []
        if rarity and rarity != "all":
            where_clause = "WHERE p.rarity = ?"
            params.append(rarity)

        query = f"""
            SELECT
                p.*,
                COALESCE(SUM(CASE WHEN l.status = 'available' THEN 1 ELSE 0 END), 0) AS stock,
                COALESCE(SUM(CASE WHEN l.status = 'reserved' THEN 1 ELSE 0 END), 0) AS reserved_count,
                COALESCE(SUM(CASE WHEN l.status = 'sold' THEN 1 ELSE 0 END), 0) AS sold_count,
                COALESCE(SUM(CASE WHEN l.status = 'invalid' THEN 1 ELSE 0 END), 0) AS invalid_count
            FROM pets p
            LEFT JOIN pet_links l ON l.pet_id = p.id
            {where_clause}
            GROUP BY p.id
            ORDER BY
                CASE WHEN COALESCE(SUM(CASE WHEN l.status = 'available' THEN 1 ELSE 0 END), 0) > 0 THEN 0 ELSE 1 END ASC,
                p.rarity_order ASC,
                p.sort_order ASC
        """
        async with self.conn.execute(query, params) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def get_pet(self, pet_id: int) -> dict[str, Any] | None:
        await self.release_expired_reservations()
        query = """
            SELECT
                p.*,
                COALESCE(SUM(CASE WHEN l.status = 'available' THEN 1 ELSE 0 END), 0) AS stock,
                COALESCE(SUM(CASE WHEN l.status = 'reserved' THEN 1 ELSE 0 END), 0) AS reserved_count,
                COALESCE(SUM(CASE WHEN l.status = 'sold' THEN 1 ELSE 0 END), 0) AS sold_count,
                COALESCE(SUM(CASE WHEN l.status = 'invalid' THEN 1 ELSE 0 END), 0) AS invalid_count
            FROM pets p
            LEFT JOIN pet_links l ON l.pet_id = p.id
            WHERE p.id = ?
            GROUP BY p.id
        """
        async with self.conn.execute(query, (pet_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_pet_price(self, pet_id: int, new_price: int) -> None:
        await self.conn.execute("UPDATE pets SET price = ? WHERE id = ?", (new_price, pet_id))
        await self.conn.commit()

    async def update_pet_media(
        self,
        pet_id: int,
        media_type: str | None,
        media_file_id: str | None = None,
        local_media_path: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE pets
            SET media_type = ?, media_file_id = ?, local_media_path = ?
            WHERE id = ?
            """,
            (media_type, media_file_id, local_media_path, pet_id),
        )
        await self.conn.commit()

    async def update_pet_media_by_slug(
        self,
        slug: str,
        media_type: str,
        local_media_path: str,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE pets
            SET media_type = ?, local_media_path = ?, media_file_id = NULL
            WHERE slug = ?
            """,
            (media_type, local_media_path, slug),
        )
        await self.conn.commit()

    # ---------- Links ----------

    async def add_links(self, pet_id: int, urls: list[str]) -> tuple[int, int]:
        """Добавляет ссылки, возвращает (добавлено, дубликаты)."""
        now = int(time.time())
        added = 0
        skipped = 0
        for raw in urls:
            url = raw.strip()
            if not url:
                continue
            try:
                await self.conn.execute(
                    "INSERT INTO pet_links (pet_id, url, status, created_at) VALUES (?, ?, 'available', ?)",
                    (pet_id, url, now),
                )
                added += 1
            except aiosqlite.IntegrityError:
                skipped += 1
        await self.conn.commit()
        return added, skipped

    async def get_links_for_pet(self, pet_id: int, statuses: tuple[str, ...] = ("available", "reserved", "invalid")) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        query = f"""
            SELECT * FROM pet_links
            WHERE pet_id = ? AND status IN ({placeholders})
            ORDER BY
                CASE status WHEN 'available' THEN 0 WHEN 'reserved' THEN 1 ELSE 2 END,
                id ASC
        """
        async with self.conn.execute(query, (pet_id, *statuses)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def delete_link(self, link_id: int) -> None:
        await self.conn.execute("DELETE FROM pet_links WHERE id = ? AND status != 'sold'", (link_id,))
        await self.conn.commit()

    async def clear_invalid_links(self, pet_id: int) -> int:
        cur = await self.conn.execute(
            "DELETE FROM pet_links WHERE pet_id = ? AND status = 'invalid'",
            (pet_id,),
        )
        await self.conn.commit()
        return cur.rowcount

    async def reserve_next_link(
        self, pet_id: int, user_id: int, reserve_seconds: int = 900
    ) -> dict[str, Any] | None:
        """Атомарно резервирует следующую доступную ссылку для зверька."""
        await self.release_expired_reservations()
        now = int(time.time())
        until = now + reserve_seconds

        async with self.conn.execute(
            """
            SELECT * FROM pet_links
            WHERE pet_id = ? AND status = 'available'
            ORDER BY id ASC
            LIMIT 1
            """,
            (pet_id,),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            link = dict(row)

        cur2 = await self.conn.execute(
            """
            UPDATE pet_links
            SET status = 'reserved', reserved_by = ?, reserved_until = ?
            WHERE id = ? AND status = 'available'
            """,
            (user_id, until, link["id"]),
        )
        await self.conn.commit()
        if cur2.rowcount == 0:
            return None
        return link

    async def mark_link_invalid(self, link_id: int) -> None:
        await self.conn.execute(
            """
            UPDATE pet_links
            SET status = 'invalid', reserved_by = NULL, reserved_until = NULL, order_id = NULL
            WHERE id = ?
            """,
            (link_id,),
        )
        await self.conn.commit()

    async def release_link(self, link_id: int) -> None:
        await self.conn.execute(
            """
            UPDATE pet_links
            SET status = 'available', reserved_by = NULL, reserved_until = NULL, order_id = NULL
            WHERE id = ? AND status = 'reserved'
            """,
            (link_id,),
        )
        await self.conn.commit()

    # ---------- Orders (1 зверёк или корзина из нескольких) ----------

    async def create_cart_order(
        self,
        user_id: int,
        username: str | None,
        items: list[dict[str, Any]],
        amount: int,
        items_summary: str,
        order_uuid: str | None = None,
        platega_tx_id: str | None = None,
        payment_url: str | None = None,
        status: str = "pending",
    ) -> dict[str, Any]:
        if not items:
            raise ValueError("Order items cannot be empty")
        now = int(time.time())
        oid = order_uuid or str(uuid.uuid4())
        first = items[0]

        cur = await self.conn.execute(
            """
            INSERT INTO orders (uuid, user_id, username, pet_id, link_id, amount, items_summary, status, platega_tx_id, payment_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                user_id,
                username,
                int(first["pet_id"]),
                int(first["link_id"]),
                int(amount),
                items_summary,
                status,
                platega_tx_id,
                payment_url,
                now,
            ),
        )
        order_id = cur.lastrowid

        for item in items:
            await self.conn.execute(
                "INSERT INTO order_items (order_id, pet_id, link_id, price) VALUES (?, ?, ?, ?)",
                (order_id, int(item["pet_id"]), int(item["link_id"]), int(item["price"])),
            )
            await self.conn.execute(
                "UPDATE pet_links SET order_id = ? WHERE id = ?",
                (order_id, int(item["link_id"])),
            )

        await self.conn.commit()
        return await self.get_order(order_id)  # type: ignore[return-value]

    async def create_order(
        self,
        user_id: int,
        username: str | None,
        pet_id: int,
        link_id: int,
        amount: int,
        order_uuid: str | None = None,
        platega_tx_id: str | None = None,
        payment_url: str | None = None,
        status: str = "pending",
    ) -> dict[str, Any]:
        pet = await self.get_pet(pet_id)
        summary = f"{pet['name']} ×1" if pet else f"Зверёк #{pet_id}"
        return await self.create_cart_order(
            user_id=user_id,
            username=username,
            items=[{"pet_id": pet_id, "link_id": link_id, "price": amount}],
            amount=amount,
            items_summary=summary,
            order_uuid=order_uuid,
            platega_tx_id=platega_tx_id,
            payment_url=payment_url,
            status=status,
        )

    async def _attach_order_items(self, order: dict[str, Any] | None) -> dict[str, Any] | None:
        if not order:
            return None
        query = """
            SELECT oi.id, oi.pet_id, oi.link_id, oi.price,
                   p.name AS pet_name, p.slug AS pet_slug, p.rarity AS pet_rarity,
                   l.url AS gift_url
            FROM order_items oi
            JOIN pets p ON p.id = oi.pet_id
            LEFT JOIN pet_links l ON l.id = oi.link_id
            WHERE oi.order_id = ?
            ORDER BY oi.id ASC
        """
        async with self.conn.execute(query, (order["id"],)) as cur:
            items = [dict(r) for r in await cur.fetchall()]

        if not items and order.get("link_id"):
            items = [
                {
                    "pet_id": order["pet_id"],
                    "link_id": order["link_id"],
                    "price": order["amount"],
                    "pet_name": order.get("pet_name", "Зверёк"),
                    "pet_slug": order.get("pet_slug", ""),
                    "pet_rarity": order.get("pet_rarity", ""),
                    "gift_url": order.get("gift_url", ""),
                }
            ]
        order["items"] = items
        if not order.get("items_summary"):
            order["items_summary"] = order.get("pet_name") or f"Заказ #{order['id']}"
        return order

    async def get_order(self, order_id: int) -> dict[str, Any] | None:
        query = """
            SELECT o.*, p.name AS pet_name, p.slug AS pet_slug, p.rarity AS pet_rarity, l.url AS gift_url
            FROM orders o
            JOIN pets p ON p.id = o.pet_id
            LEFT JOIN pet_links l ON l.id = o.link_id
            WHERE o.id = ?
        """
        async with self.conn.execute(query, (order_id,)) as cur:
            row = await cur.fetchone()
            return await self._attach_order_items(dict(row) if row else None)

    async def get_order_by_tx_or_uuid(self, tx_id: str) -> dict[str, Any] | None:
        query = """
            SELECT o.*, p.name AS pet_name, p.slug AS pet_slug, p.rarity AS pet_rarity, l.url AS gift_url
            FROM orders o
            JOIN pets p ON p.id = o.pet_id
            LEFT JOIN pet_links l ON l.id = o.link_id
            WHERE o.platega_tx_id = ? OR o.uuid = ?
            LIMIT 1
        """
        async with self.conn.execute(query, (tx_id, tx_id)) as cur:
            row = await cur.fetchone()
            return await self._attach_order_items(dict(row) if row else None)

    async def get_pending_platega_orders(self) -> list[dict[str, Any]]:
        query = """
            SELECT o.*, p.name AS pet_name, l.url AS gift_url
            FROM orders o
            JOIN pets p ON p.id = o.pet_id
            LEFT JOIN pet_links l ON l.id = o.link_id
            WHERE o.status = 'pending' AND o.platega_tx_id IS NOT NULL AND o.platega_tx_id != ''
            ORDER BY o.id ASC
        """
        async with self.conn.execute(query) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        result = []
        for r in rows:
            attached = await self._attach_order_items(r)
            if attached:
                result.append(attached)
        return result

    async def confirm_order(self, order_id: int) -> dict[str, Any] | None:
        """Помечает заказ оплаченным, а ВСЕ ссылки в заказе — проданными."""
        now = int(time.time())
        cur = await self.conn.execute(
            "UPDATE orders SET status = 'confirmed', paid_at = ? WHERE id = ? AND status = 'pending'",
            (now, order_id),
        )
        if cur.rowcount == 0:
            await self.conn.commit()
            return None

        order = await self.get_order(order_id)
        if order:
            link_ids = {int(i["link_id"]) for i in order.get("items", []) if i.get("link_id")}
            if order.get("link_id"):
                link_ids.add(int(order["link_id"]))
            if link_ids:
                placeholders = ",".join("?" for _ in link_ids)
                await self.conn.execute(
                    f"UPDATE pet_links SET status = 'sold', reserved_until = NULL WHERE id IN ({placeholders})",
                    list(link_ids),
                )
        await self.conn.commit()
        return order

    async def cancel_order(self, order_id: int, new_status: str = "canceled") -> bool:
        cur = await self.conn.execute(
            "UPDATE orders SET status = ? WHERE id = ? AND status = 'pending'",
            (new_status, order_id),
        )
        if cur.rowcount == 0:
            await self.conn.commit()
            return False

        order = await self.get_order(order_id)
        if order:
            link_ids = {int(i["link_id"]) for i in order.get("items", []) if i.get("link_id")}
            if order.get("link_id"):
                link_ids.add(int(order["link_id"]))
            if link_ids:
                placeholders = ",".join("?" for _ in link_ids)
                await self.conn.execute(
                    f"""
                    UPDATE pet_links
                    SET status = 'available', reserved_by = NULL, reserved_until = NULL, order_id = NULL
                    WHERE id IN ({placeholders}) AND status = 'reserved'
                    """,
                    list(link_ids),
                )
        await self.conn.commit()
        return True

    async def get_stats(self) -> dict[str, Any]:
        await self.release_expired_reservations()
        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS total_orders,
                COALESCE(SUM(CASE WHEN status = 'confirmed' THEN 1 ELSE 0 END), 0) AS paid_orders,
                COALESCE(SUM(CASE WHEN status = 'confirmed' THEN amount ELSE 0 END), 0) AS total_revenue,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_orders
            FROM orders
            """
        ) as cur:
            orders_row = dict(await cur.fetchone())

        async with self.conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'available' THEN 1 ELSE 0 END), 0) AS available_links,
                COALESCE(SUM(CASE WHEN status = 'reserved' THEN 1 ELSE 0 END), 0) AS reserved_links,
                COALESCE(SUM(CASE WHEN status = 'sold' THEN 1 ELSE 0 END), 0) AS sold_links,
                COALESCE(SUM(CASE WHEN status = 'invalid' THEN 1 ELSE 0 END), 0) AS invalid_links
            FROM pet_links
            """
        ) as cur:
            links_row = dict(await cur.fetchone())

        return {**orders_row, **links_row}

    async def get_recent_orders(self, limit: int = 10) -> list[dict[str, Any]]:
        query = """
            SELECT o.*, p.name AS pet_name
            FROM orders o
            JOIN pets p ON p.id = o.pet_id
            ORDER BY o.id DESC
            LIMIT ?
        """
        async with self.conn.execute(query, (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]
