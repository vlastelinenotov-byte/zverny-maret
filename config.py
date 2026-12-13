from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv() -> bool:
        return False

load_dotenv()


def _resolve_data_dir() -> Path:
    custom = os.getenv("DATA_DIR", "").strip()
    if custom:
        p = Path(custom)
    elif Path("/app/data").exists():
        # Стандартная постоянная папка на Bothost
        p = Path("/app/data")
    else:
        p = Path(__file__).resolve().parent / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _parse_admin_ids(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return result


@dataclass(slots=True)
class Config:
    bot_token: str = field(default_factory=lambda: os.getenv("BOT_TOKEN", "").strip())
    admin_ids: set[int] = field(default_factory=lambda: _parse_admin_ids(os.getenv("ADMIN_IDS", "")))

    channel_username: str = field(default_factory=lambda: os.getenv("CHANNEL_USERNAME", "@samayavigoda").strip())
    chat_username: str = field(default_factory=lambda: os.getenv("CHAT_USERNAME", "@marketzverky").strip())

    support_contact: str = field(default_factory=lambda: os.getenv("SUPPORT_CONTACT", "@zverysupport").strip())
    bot_display_name: str = field(
        default_factory=lambda: os.getenv("BOT_DISPLAY_NAME", "ЗВЕРИНЫЙ МАРКЕТ").strip()
    )
    bot_username: str = field(default_factory=lambda: os.getenv("BOT_USERNAME", "@zverinymarketbot").strip())

    # Telegram Mini App (веб-версия внутри бота) + HTTP сервер на Bothost
    webapp_url: str = field(default_factory=lambda: os.getenv("WEBAPP_URL", "").strip().rstrip("/"))
    web_host: str = field(default_factory=lambda: os.getenv("WEB_HOST", "0.0.0.0").strip())
    web_port: int = field(
        default_factory=lambda: int(os.getenv("PORT") or os.getenv("SERVER_PORT") or os.getenv("WEB_PORT") or "8080")
    )

    platega_merchant_id: str = field(default_factory=lambda: os.getenv("PLATEGA_MERCHANT_ID", "").strip())
    platega_secret: str = field(default_factory=lambda: os.getenv("PLATEGA_SECRET", "").strip())
    platega_api_url: str = field(
        default_factory=lambda: os.getenv("PLATEGA_API_URL", "https://app.platega.io").rstrip("/")
    )
    platega_payment_method: int = field(
        default_factory=lambda: int(os.getenv("PLATEGA_PAYMENT_METHOD", "2"))
    )
    platega_return_url: str = field(default_factory=lambda: os.getenv("PLATEGA_RETURN_URL", "").strip())

    max_transaction_amount: int = field(
        default_factory=lambda: min(int(os.getenv("MAX_TRANSACTION_AMOUNT", "10000")), 10000)
    )
    reservation_minutes: int = field(default_factory=lambda: int(os.getenv("RESERVATION_MINUTES", "15")))
    yandex_cookie: str = field(default_factory=lambda: os.getenv("YANDEX_COOKIE", "").strip())
    # Домашний агент проверки ссылок (российский IP + куки Яндекса).
    agent_token: str = field(default_factory=lambda: os.getenv("AGENT_TOKEN", "").strip())
    agent_wait_seconds: int = field(
        default_factory=lambda: max(3, min(int(os.getenv("AGENT_WAIT_SECONDS", "15")), 40))
    )

    data_dir: Path = field(default_factory=_resolve_data_dir)
    media_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent / "media")
    webapp_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent / "webapp")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "shop.db"

    @property
    def platega_configured(self) -> bool:
        return bool(self.platega_merchant_id and self.platega_secret)


RARITY_FOLDERS: list[tuple[str, str, str]] = [
    ("all", "Все зверьки", "🐾"),
    ("basic", "Базовый минимум", "⚪"),
    ("rare", "Редкие", "🔵"),
    ("unique", "Уникальные", "🟣"),
    ("legendary", "Легендарные", "🟡"),
    ("luxury", "Роскошный максимум", "👑"),
]

RARITY_META: dict[str, tuple[str, str, int]] = {
    "basic": ("Базовый минимум", "⚪", 1),
    "rare": ("Редкие", "🔵", 2),
    "unique": ("Уникальные", "🟣", 3),
    "legendary": ("Легендарные", "🟡", 4),
    "luxury": ("Роскошный максимум", "👑", 5),
}

# Точные ID зверьков в SSR HTML Яндекс Маркета (data-zone-name="petResultPopup")
YANDEX_PET_IDS: dict[str, str] = {
    "zefirka": "wheel_pets_zefirka",
    "lomtik": "wheel_pets_lomtik",
    "borisovna": "wheel_pets_borisovna",
    "semechka": "wheel_pets_semechka",
    "piksel": "wheel_pets_pixel",
    "konspirun": "wheel_pets_konspirun",
    "iriska": "wheel_pets_iriska",
    "don_pedro": "wheel_pets_pedro",
    "plombir": "wheel_pets_plombir",
    "zherar": "wheel_pets_gerard_martin",
    "aristarh": "wheel_pets_aristarkh",
    "dzenni": "wheel_pets_dzenny",
    "nudls": "wheel_pets_noodles",
}

# Начальный каталог из 13 зверьков
DEFAULT_PETS: list[dict] = [
    # Базовый минимум
    {"slug": "zefirka", "name": "Зефирка", "rarity": "basic", "price": 50, "sort_order": 1},
    {"slug": "lomtik", "name": "Ломтик", "rarity": "basic", "price": 50, "sort_order": 2},
    {"slug": "borisovna", "name": "Борисовна", "rarity": "basic", "price": 50, "sort_order": 3},
    # Редкие
    {"slug": "semechka", "name": "Семечка", "rarity": "rare", "price": 150, "sort_order": 4},
    {"slug": "piksel", "name": "Пиксель", "rarity": "rare", "price": 200, "sort_order": 5},
    {"slug": "konspirun", "name": "Конспирун", "rarity": "rare", "price": 300, "sort_order": 6},
    # Уникальные
    {"slug": "iriska", "name": "Ириска", "rarity": "unique", "price": 500, "sort_order": 7},
    {"slug": "don_pedro", "name": "Дон Педро", "rarity": "unique", "price": 600, "sort_order": 8},
    {"slug": "plombir", "name": "Пломбир", "rarity": "unique", "price": 700, "sort_order": 9},
    {"slug": "zherar", "name": "Жерар", "rarity": "unique", "price": 700, "sort_order": 10},
    # Легендарные
    {"slug": "aristarh", "name": "Аристарх", "rarity": "legendary", "price": 900, "sort_order": 11},
    {"slug": "dzenni", "name": "Дзенни", "rarity": "legendary", "price": 1000, "sort_order": 12},
    # Роскошный максимум
    {"slug": "nudls", "name": "Нудлс", "rarity": "luxury", "price": 3000, "sort_order": 13},
]
