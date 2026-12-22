import logging

from fastapi import APIRouter, HTTPException

from app.schemas.sms import SMSInboundRequest, SMSOutboundResponse
from app.services.sms.command_router import route

router = APIRouter(prefix="/sms", tags=["sms"])
logger = logging.getLogger(__name__)


async def _help_agent(phone: str, message: str) -> dict:
    # Imported lazily so deterministic commands work without the Help Agent's
    # heavy/optional dependencies (OpenAI, Pinecone, Kafka).
    from app.services.agents.help_agent import handle_sms

    return await handle_sms(phone=phone, user_message=message)


@router.post("/inbound", response_model=SMSOutboundResponse)
async def inbound_sms(req: SMSInboundRequest) -> SMSOutboundResponse:
    # 1. Deterministic command router — no LLM involved.
    routed = route(req.phone, req.message)
    if routed is not None:
        return SMSOutboundResponse(reply=routed.reply)

    # 2. Free text -> Help Agent.
    try:
        result = await _help_agent(req.phone, req.message)
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Help Agent failed")
        raise HTTPException(status_code=502, detail=f"Help Agent error: {e}")
    return SMSOutboundResponse(**result)
