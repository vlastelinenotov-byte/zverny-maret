from __future__ import annotations

import html as html_lib
import json
import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp

from config import YANDEX_PET_IDS

if TYPE_CHECKING:  # pragma: no cover
    from db import Database

logger = logging.getLogger(__name__)

CHECKER_VERSION = "1.2.0"


class CheckStatus(str, Enum):
    VALID = "valid"                  # Подтверждено: PET_INVITEE_STATUS_ALREADY_OWNED (+ совпал зверёк)
    MISMATCH = "mismatch"            # Ссылка живая, но в ней ДРУГОЙ зверёк!
    INVALID = "invalid"              # Ссылка не от Маркета / уже активирована / истекла / недействительна
    CAPTCHA_OR_AUTH = "captcha_auth" # Требуется капча или обновление кук Яндекса
    SKIPPED = "skipped"              # Проверка выключена, куки не заданы или зверёк в списке исключений
    UNKNOWN = "unknown"              # Не удалось однозначно распознать ответ


@dataclass(slots=True)
class LinkCheckResult:
    status: CheckStatus
    detail: str
    final_url: str = ""
    detected_pet_id: str = ""
    invitee_status: str = ""

    def as_dict(self, *, agent_id: str = "", elapsed_ms: int = 0) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "detail": self.detail,
            "final_url": self.final_url,
            "detected_pet_id": self.detected_pet_id,
            "invitee_status": self.invitee_status,
            "agent_id": agent_id,
            "elapsed_ms": int(elapsed_ms),
            "checker_version": CHECKER_VERSION,
        }


INVALID_STATUSES = {
    "PET_INVITEE_STATUS_ALREADY_CLAIMED",
    "PET_INVITEE_STATUS_ALREADY_TAKEN",
    "PET_INVITEE_STATUS_CLAIMED",
    "PET_INVITEE_STATUS_EXPIRED",
    "PET_INVITEE_STATUS_NOT_FOUND",
    "PET_INVITEE_STATUS_INVALID",
    "PET_INVITEE_STATUS_UNAVAILABLE",
}

INVALID_MARKERS = (
    "уже забрали",
    "уже кто-то забрал",
    "уже получил",
    "подарок уже",
    "ссылка недействительн",
    "недействительная ссылка",
    "срок действия ссылки",
    "зверька уже нет",
    "не удалось найти подарок",
)

CAPTCHA_URL_MARKERS = (
    "showcaptcha",
    "smartcaptcha",
    "/captcha",
    "passport.yandex.ru/auth",
)

CAPTCHA_TEXT_MARKERS = (
    "вы не робот",
    "подтвердите, что запросы отправляли вы",
    "showcaptcha",
)

ALLOWED_HOSTS = ("market.yandex.ru", "m.market.yandex.ru", "ya.cc", "yandex.ru")

POPUP_RE = re.compile(
    r'data-zone-name=["\']petResultPopup["\'][^>]*data-zone-data=["\']([^"\']+)["\']'
    r'|data-zone-data=["\']([^"\']+)["\'][^>]*data-zone-name=["\']petResultPopup["\']',
    re.IGNORECASE,
)

INVITEE_RE = re.compile(r'inviteeStatus(?:&quot;|")?\s*:\s*(?:&quot;|")([A-Z0-9_]+)(?:&quot;|")')
PET_ID_RE = re.compile(r'petId(?:&quot;|")?\s*:\s*(?:&quot;|")(wheel_pets_[a-z0-9_]+)(?:&quot;|")')

# Современная разметка: SSR-скрипт с объектом petInviteeInfo
INVITEE_INFO_RE = re.compile(
    r'"petInviteeInfo"\s*:\s*\{\s*"status"\s*:\s*"([A-Z0-9_]+)"\s*,\s*"petId"\s*:\s*"([A-Za-z0-9_]+)"'
)


def normalize_cookie_header(raw: str) -> str:
    """Приводит вставленную из браузера строку к виду, пригодному для заголовка Cookie."""
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:]
    # Убираем переносы строк и лишние пробелы, но НЕ трогаем значения кук.
    text = " ".join(text.split())
    return text.strip().strip(";").strip()


def _extract_popup_data(raw_html: str) -> dict[str, Any]:
    m = POPUP_RE.search(raw_html)
    if m:
        payload = html_lib.unescape(m.group(1) or m.group(2) or "")
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass

    result: dict[str, Any] = {}

    im = INVITEE_INFO_RE.search(raw_html)
    if im:
        result["inviteeStatus"] = im.group(1)
        result["petId"] = im.group(2)

    if "inviteeStatus" not in result:
        inv = INVITEE_RE.search(raw_html)
        if inv:
            result["inviteeStatus"] = inv.group(1)

    if "petId" not in result:
        pm = PET_ID_RE.search(raw_html)
        if pm:
            result["petId"] = pm.group(1)

    return result


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _is_yandex_market_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and any(
            host == h or host.endswith("." + h) for h in ALLOWED_HOSTS
        )
    except Exception:
        return False


def _result_from_agent_payload(payload: dict[str, Any]) -> LinkCheckResult:
    raw_status = str(payload.get("status") or "unknown")
    try:
        status = CheckStatus(raw_status)
    except ValueError:
        status = CheckStatus.UNKNOWN

    detail = str(payload.get("detail") or "").strip()
    agent_id = str(payload.get("agent_id") or "agent").strip()
    elapsed_ms = payload.get("elapsed_ms")
    suffix = f" [агент {agent_id}"
    if isinstance(elapsed_ms, (int, float)) and elapsed_ms > 0:
        suffix += f", {int(elapsed_ms)} мс"
    suffix += "]"
    detail = (detail + suffix).strip()

    return LinkCheckResult(
        status=status,
        detail=detail,
        final_url=str(payload.get("final_url") or ""),
        detected_pet_id=str(payload.get("detected_pet_id") or ""),
        invitee_status=str(payload.get("invitee_status") or ""),
    )


async def check_yandex_gift_link_direct(
    url: str,
    pet_name: str,
    cookie_header: str,
    pet_slug: str = "",
    timeout_sec: int = 12,
) -> LinkCheckResult:
    """Прямая SSR-проверка ссылки с текущего хоста (без агента)."""
    cookie_header = normalize_cookie_header(cookie_header)
    if not cookie_header:
        return LinkCheckResult(
            status=CheckStatus.SKIPPED,
            detail="Куки Яндекс Маркета не заданы — онлайн-проверка пропущена.",
            final_url=url,
        )

    if not _is_yandex_market_url(url):
        return LinkCheckResult(
            status=CheckStatus.INVALID,
            detail="Ссылка не ведёт на Яндекс Маркет (неверный домен).",
            final_url=url,
        )

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Cookie": cookie_header,
    }

    expected_pet_id = YANDEX_PET_IDS.get(pet_slug, "")
    timeout = aiohttp.ClientTimeout(total=timeout_sec)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, allow_redirects=True) as resp:
                final_url = str(resp.url)
                raw_html = await resp.text(errors="ignore")
                norm_url = final_url.lower()
                norm_text = _normalize(raw_html)

                if any(m in norm_url for m in CAPTCHA_URL_MARKERS) or any(
                    m in norm_text for m in CAPTCHA_TEXT_MARKERS
                ):
                    return LinkCheckResult(
                        status=CheckStatus.CAPTCHA_OR_AUTH,
                        detail="Яндекс запросил SmartCaptcha или повторный вход (обновите куки в /admin).",
                        final_url=final_url,
                    )

                parsed_final = urlparse(final_url)
                if resp.status >= 400 or "/pets" not in (parsed_final.path or "").lower():
                    return LinkCheckResult(
                        status=CheckStatus.INVALID,
                        detail=f"Ссылка не ведёт на страницу зверька (HTTP {resp.status}, путь: {parsed_final.path or '/'}).",
                        final_url=final_url,
                    )

                popup = _extract_popup_data(raw_html)
                invitee_status = str(popup.get("inviteeStatus") or "").upper()
                detected_pet_id = str(popup.get("petId") or "")

                if invitee_status == "PET_INVITEE_STATUS_ALREADY_OWNED":
                    if expected_pet_id and detected_pet_id and detected_pet_id != expected_pet_id:
                        return LinkCheckResult(
                            status=CheckStatus.MISMATCH,
                            detail=(
                                f"В ссылке другой зверёк! Ожидался {expected_pet_id}, "
                                f"а по ссылке оказался {detected_pet_id}."
                            ),
                            final_url=final_url,
                            detected_pet_id=detected_pet_id,
                            invitee_status=invitee_status,
                        )
                    return LinkCheckResult(
                        status=CheckStatus.VALID,
                        detail=f"SSR подтвердил: «{pet_name} у вас уже есть» ({detected_pet_id or 'ok'}).",
                        final_url=final_url,
                        detected_pet_id=detected_pet_id,
                        invitee_status=invitee_status,
                    )

                if invitee_status in INVALID_STATUSES:
                    return LinkCheckResult(
                        status=CheckStatus.INVALID,
                        detail=f"Ссылка неактивна (статус Маркета: {invitee_status}).",
                        final_url=final_url,
                        detected_pet_id=detected_pet_id,
                        invitee_status=invitee_status,
                    )

                if any(m in norm_text for m in INVALID_MARKERS):
                    return LinkCheckResult(
                        status=CheckStatus.INVALID,
                        detail="Подарочная ссылка уже активирована или недействительна.",
                        final_url=final_url,
                        detected_pet_id=detected_pet_id,
                        invitee_status=invitee_status,
                    )

                pet_lower = pet_name.lower().strip()
                if f"{pet_lower} у вас уже есть" in norm_text:
                    return LinkCheckResult(
                        status=CheckStatus.VALID,
                        detail=f"Подтверждено по тексту SSR: «{pet_name} у вас уже есть».",
                        final_url=final_url,
                        detected_pet_id=detected_pet_id,
                        invitee_status=invitee_status,
                    )
                if "у вас уже есть" in norm_text:
                    return LinkCheckResult(
                        status=CheckStatus.MISMATCH,
                        detail=f"В ссылке другой зверёк — не совпадает с «{pet_name}»!",
                        final_url=final_url,
                        detected_pet_id=detected_pet_id,
                        invitee_status=invitee_status,
                    )

                return LinkCheckResult(
                    status=CheckStatus.UNKNOWN,
                    detail=(
                        f"HTTP {resp.status}, статус={invitee_status or 'не найден'} "
                        "(возможно, куки устарели или аккаунт не авторизован)."
                    ),
                    final_url=final_url,
                    detected_pet_id=detected_pet_id,
                    invitee_status=invitee_status,
                )
    except aiohttp.ClientError as exc:
        logger.warning("Yandex link check network error: %s", exc)
        return LinkCheckResult(
            status=CheckStatus.UNKNOWN,
            detail=f"Сетевая ошибка при проверке ссылки: {exc}",
        )
    except Exception as exc:  # noqa: BLE001 — агент не должен падать из-за парсинга
        logger.exception("Unexpected Yandex check error: %s", exc)
        return LinkCheckResult(
            status=CheckStatus.UNKNOWN,
            detail=f"Непредвиденная ошибка проверки: {exc}",
        )


async def check_yandex_gift_link(
    url: str,
    pet_name: str,
    cookie_header: str,
    pet_slug: str = "",
    skip_slugs: set[str] | None = None,
    timeout_sec: int = 12,
    *,
    mode: str = "direct",
    db: "Database | None" = None,
    wait_agent_sec: float = 15.0,
) -> LinkCheckResult:
    """Проверка подарочной ссылки.

    mode="agent"  — задачу выполняет домашний агент с российским IP (рекомендуется);
    mode="direct" — проверка этим же процессом (на Bothost почти всегда SmartCaptcha).

    В режиме агента при офлайне/таймауте автоматически выполняется прямая проверка.
    """
    if not _is_yandex_market_url(url):
        return LinkCheckResult(
            status=CheckStatus.INVALID,
            detail="Ссылка не ведёт на Яндекс Маркет (неверный домен).",
            final_url=url,
        )

    if skip_slugs and pet_slug in skip_slugs:
        return LinkCheckResult(
            status=CheckStatus.SKIPPED,
            detail=f"Проверка для «{pet_name}» пропущена (защита от случайного получения на проверочный аккаунт).",
            final_url=url,
        )

    cookie_header = normalize_cookie_header(cookie_header)
    use_agent = mode == "agent" and db is not None

    if use_agent:
        try:
            agent = await db.get_agent_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось получить статус агента: %s", exc)
            agent = {"online": False}

        if agent.get("online"):
            try:
                task_id = await db.create_check_task(
                    url=url,
                    pet_slug=pet_slug,
                    pet_name=pet_name,
                    cookie=cookie_header,
                    ttl_seconds=int(wait_agent_sec) + 30,
                )
                payload = await db.wait_check_result(task_id, timeout=wait_agent_sec)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ошибка очереди агента: %s", exc)
                payload = None

            if payload:
                return _result_from_agent_payload(payload)

            logger.warning("Агент не вернул результат за %.0f c — прямая проверка", wait_agent_sec)
            direct = await check_yandex_gift_link_direct(
                url, pet_name, cookie_header, pet_slug, timeout_sec
            )
            direct.detail = (
                f"Агент не ответил за {wait_agent_sec:.0f} с. " + direct.detail
            ).strip()
            return direct

        # Агент офлайн — не ждём, проверяем напрямую (или пропускаем без кук).
        direct = await check_yandex_gift_link_direct(
            url, pet_name, cookie_header, pet_slug, timeout_sec
        )
        direct.detail = ("Агент офлайн — проверял сервер. " + direct.detail).strip()
        return direct

    return await check_yandex_gift_link_direct(url, pet_name, cookie_header, pet_slug, timeout_sec)
