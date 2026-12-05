"""Typed intake endpoints used by dispatch clients; OpenAPI includes each module's fields."""

from fastapi import APIRouter, HTTPException
from app.intake_fields import PAYLOADS
from app.schemas import ActionResult
from app.services import service_for
from app.services.review_auth import ReviewError

router = APIRouter(prefix="/api/intake", tags=["资料登记"])


def register(module, model):
    service = service_for(module)

    def register_entry(payload: model):
        try:
            entry, missing = service.create_entry(
                payload.model_dump(by_alias=True, exclude_none=True)
            )
        except ReviewError as error:
            raise HTTPException(status_code=error.status, detail=error.detail)
        if missing:
            raise HTTPException(422, detail={"missing": missing})
        return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)

    router.add_api_route(
        "/" + module,
        register_entry,
        methods=["POST"],
        status_code=201,
        response_model=ActionResult,
        name=f"intake_{module}",
        summary=f"登记{service.ENTITY}",
    )


for module_key, payload_model in PAYLOADS.items():
    register(module_key, payload_model)
