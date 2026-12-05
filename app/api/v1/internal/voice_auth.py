import secrets

from fastapi import Header, HTTPException, status

from app.core.bindings import get_runtime_setting
from app.core.config import settings


async def verify_voice_ai_service_key(
    x_shopflow_internal_key: str | None = Header(
        default=None,
        alias="X-ShopFlow-Internal-Key",
        description="Dedicated server-to-server key for ShopFlow Voice AI",
    ),
) -> str:
    expected = get_runtime_setting(
        "VOICE_AI_INTERNAL_SERVICE_TOKEN",
        default=settings.VOICE_AI_INTERNAL_SERVICE_TOKEN,
    )

    if not expected or not expected.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice AI internal authentication is not configured",
        )

    if not x_shopflow_internal_key or not x_shopflow_internal_key.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-ShopFlow-Internal-Key header",
        )

    if not secrets.compare_digest(
        x_shopflow_internal_key.strip().encode("utf-8"),
        expected.strip().encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid internal service credential",
        )

    return "SHOPFLOW_VOICE_AI"
