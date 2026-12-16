"""Handlers package — combines all sub-routers in priority order."""
from aiogram import Router

from .admin_router import router as admin_router
from .ym_router import router as ym_router
from .sc_router import router as sc_router, chat_search_router
from .yms_router import router as yms_router
from .spotify_router import router as spotify_router
from .inline_router import router as inline_router
from .audio_tag_router import router as audio_tag_router
from .vk_router import router as vk_router
from .url_router import router as url_router
from .collection_router import router as collection_router
from .import_router import router as import_router
from .fallback import router as fallback_router  # must be last

router = Router()
router.include_router(admin_router)
router.include_router(ym_router)
router.include_router(sc_router)
router.include_router(yms_router)
router.include_router(spotify_router)
router.include_router(inline_router)
router.include_router(import_router)
router.include_router(audio_tag_router)
router.include_router(vk_router)
router.include_router(collection_router)
router.include_router(url_router)
router.include_router(chat_search_router)
router.include_router(fallback_router)

__all__ = ["router"]
