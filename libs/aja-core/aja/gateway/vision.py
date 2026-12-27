import asyncio
import base64
import logging
import mimetypes
import os
import uuid
import httpx
from pathlib import Path
from typing import Optional, Any
from aja.config import PROJECT_ROOT, DATA_DIR
from aja.core.exceptions import CapabilityUnavailableError

logger = logging.getLogger(__name__)

class VisionBridge:
    """
    Enriches incoming media with semantic descriptions.
    Enables 'Vision-to-Text' bridge for the AJA Gateway.
    """

    MAX_CACHE_FILES = 50

    def __init__(self, cache_dir: Optional[str] = None, gateway: Optional[Any] = None):
        if cache_dir is None:
            cache_dir = str(DATA_DIR / "gateway" / "cache" / "images")
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.gateway = gateway

    def _sweep_cache(self) -> None:
        """Best-effort eviction keeping only the newest MAX_CACHE_FILES files."""
        try:
            files = sorted(
                (p for p in self.cache_dir.glob("*") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in files[self.MAX_CACHE_FILES:]:
                stale.unlink(missing_ok=True)
                logger.debug("Vision cache sweep removed %s", stale.name)
        except Exception as e:
            # best-effort: never fail an image capture over cache hygiene
            logger.debug("Vision cache sweep skipped: %s", e)

    async def describe_image(self, image_data: bytes, ext: str = ".jpg") -> str:
        """
        Processes an image and returns a text description via VLM.
        Fails loudly if no VLM gateway is configured.
        """
        filename = f"aja_img_{uuid.uuid4().hex[:8]}{ext}"
        filepath = self.cache_dir / filename

        with open(filepath, "wb") as f:
            f.write(image_data)

        logger.info(f"AJA Gateway: Image cached at {filepath}")
        self._sweep_cache()

        if self.gateway is None:
            raise CapabilityUnavailableError(
                "VLM Gateway not configured for vision analysis. Run `aja doctor`.",
                component="VisionBridge",
            )

        if hasattr(self.gateway, "describe_multimodal"):
            res = self.gateway.describe_multimodal(image_data, prompt="Describe this image in detail.")
            if asyncio.iscoroutine(res):
                return await res
            return str(res)
        elif hasattr(self.gateway, "chat"):
            norm_ext = ext if ext.startswith(".") else f".{ext}"
            mime = mimetypes.guess_type(f"file{norm_ext}")[0] or "image/jpeg"
            b64 = base64.b64encode(image_data).decode("ascii")
            data_url = f"data:{mime};base64,{b64}"
            res = self.gateway.chat(
                model="gemini-2.5-flash",
                prompt=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Describe this image in detail."},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
            )
            if asyncio.iscoroutine(res):
                return await res
            return str(res)
        else:
            raise CapabilityUnavailableError(
                "Provided gateway does not support describe_multimodal or chat.",
                component="VisionBridge",
            )

    async def download_and_describe(self, url: str, headers: Optional[dict] = None) -> str:
        """Downloads an image from a URL and describes it."""
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                return await self.describe_image(resp.content)
        except CapabilityUnavailableError:
            raise
        except Exception as e:
            logger.error(f"AJA Vision download failure: {e}")
            return f"[AJA Vision Bridge: Failed to download image from {url}]"
