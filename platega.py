from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp
import qrcode

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PlategaTransaction:
    tx_id: str
    payment_url: str
    status: str
    raw: dict[str, Any]


class PlategaError(Exception):
    pass


class PlategaClient:
    def __init__(
        self,
        merchant_id: str,
        secret: str,
        api_url: str = "https://app.platega.io",
        payment_method: int = 2,
        max_amount: int = 10000,
    ) -> None:
        self.merchant_id = merchant_id
        self.secret = secret
        self.api_url = api_url.rstrip("/")
        self.payment_method = payment_method
        self.max_amount = min(max_amount, 10000)

    @property
    def is_configured(self) -> bool:
        return bool(self.merchant_id and self.secret)

    def _headers(self) -> dict[str, str]:
        return {
            "X-MerchantId": self.merchant_id,
            "X-Secret": self.secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def create_transaction(
        self,
        order_uuid: str,
        amount: int,
        description: str,
        return_url: str = "",
        failed_url: str = "",
        payload: str = "",
    ) -> PlategaTransaction:
        if not self.is_configured:
            raise PlategaError("Platega API ключи не настроены")
        if amount <= 0 or amount > self.max_amount:
            raise PlategaError(
                f"Сумма платежа ({amount} ₽) выходит за допустимый лимит (1..{self.max_amount} ₽)"
            )

        body: dict[str, Any] = {
            "id": order_uuid,
            "paymentMethod": self.payment_method,
            "paymentDetails": {
                "amount": float(amount),
                "currency": "RUB",
            },
            "description": description[:255],
        }
        if return_url:
            body["return"] = return_url
            body["returnUrl"] = return_url
        if failed_url:
            body["failedUrl"] = failed_url
        if payload:
            body["payload"] = payload

        # Сначала пробуем актуальный v2 endpoint, при 404/405 откатываемся на v1
        endpoints = [
            f"{self.api_url}/v2/transaction/process",
            f"{self.api_url}/transaction/process",
        ]

        last_error = "Неизвестная ошибка Platega"
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for endpoint in endpoints:
                try:
                    async with session.post(endpoint, json=body, headers=self._headers()) as resp:
                        text = await resp.text()
                        if resp.status in (404, 405):
                            last_error = f"{endpoint} -> HTTP {resp.status}: {text[:200]}"
                            continue
                        if resp.status >= 400:
                            last_error = f"HTTP {resp.status}: {text[:300]}"
                            logger.warning("Platega create error on %s: %s", endpoint, last_error)
                            continue

                        data = await resp.json(content_type=None)
                        tx_id = str(
                            data.get("transactionId")
                            or data.get("id")
                            or order_uuid
                        )
                        pay_url = str(
                            data.get("url")
                            or data.get("redirect")
                            or data.get("paymentUrl")
                            or ""
                        )
                        status = str(data.get("status") or "PENDING").upper()
                        if not pay_url:
                            last_error = f"Platega не вернул ссылку на оплату: {data}"
                            continue

                        return PlategaTransaction(
                            tx_id=tx_id,
                            payment_url=pay_url,
                            status=status,
                            raw=data,
                        )
                except aiohttp.ClientError as exc:
                    last_error = f"Сетевая ошибка Platega: {exc}"
                    logger.exception("Platega network error")

        raise PlategaError(last_error)

    async def get_transaction_status(self, tx_id: str) -> tuple[str, dict[str, Any]]:
        if not self.is_configured:
            raise PlategaError("Platega API ключи не настроены")

        endpoint = f"{self.api_url}/transaction/{tx_id}"
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(endpoint, headers=self._headers()) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise PlategaError(f"Ошибка проверки статуса HTTP {resp.status}: {text[:200]}")
                data = await resp.json(content_type=None)
                status = str(data.get("status") or "PENDING").upper()
                return status, data


def generate_qr_png(url: str) -> bytes:
    """Генерирует QR-код в PNG (в памяти) для отправки пользователю в Telegram."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
