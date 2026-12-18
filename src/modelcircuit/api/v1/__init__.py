from fastapi import APIRouter

from modelcircuit.api.v1 import chat, models

router = APIRouter(prefix="/v1")
router.include_router(chat.router)
router.include_router(models.router)
