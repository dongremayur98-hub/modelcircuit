from typing import Annotated

from fastapi import APIRouter, Depends, Request

from modelcircuit.api.deps import require_api_key
from modelcircuit.auth.api_keys import AuthContext
from modelcircuit.routing.router import ModelRouter
from modelcircuit.schemas.openai import ModelCard, ModelList

router = APIRouter(tags=["models"])


@router.get("/models")
async def list_models(
    request: Request, _: Annotated[AuthContext, Depends(require_api_key)]
) -> ModelList:
    model_router: ModelRouter = request.app.state.model_router
    providers = request.app.state.providers
    return ModelList(
        data=[
            ModelCard(id=r.public_model, owned_by=r.provider)
            for r in model_router.all()
            if r.provider in providers
        ]
    )
