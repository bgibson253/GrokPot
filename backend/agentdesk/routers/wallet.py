"""Wallet UI endpoints; all responses exclude card secrets."""
import asyncio
from fastapi import APIRouter, HTTPException, Response
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from .. import db, store, wallet

class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError:
                raise HTTPException(422, 'Invalid wallet request. Check the entered fields.') from None
        return handler

router = APIRouter(prefix='/api/wallet', tags=['wallet'], route_class=PrivateRoute)

class Unlock(BaseModel):
    password: SecretStr = Field(max_length=1024)

class WalletPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    card_number: SecretStr | None = None
    expiry: str = Field(max_length=7)
    billing: dict[str, str]
    origins: list[str] = Field(max_length=50)

class Attachment(BaseModel):
    attached: bool

async def invoke(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(503, 'Wallet storage is unavailable.') from None

@router.get('')
async def get_wallet(response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return await invoke(wallet.status)

@router.post('/unlock')
async def unlock(payload: Unlock, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return await invoke(wallet.unlock, payload.password.get_secret_value())

@router.post('/lock')
async def lock():
    return await invoke(wallet.lock)

@router.put('')
async def save(payload: WalletPatch, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    fields = payload.model_dump(exclude={'card_number'})
    if payload.card_number is not None:
        fields['card_number'] = payload.card_number.get_secret_value()
    return await invoke(wallet.save, fields)

@router.put('/agents/{agent_id}')
async def attach(agent_id: int, payload: Attachment):
    if await db.run_db(store.get_agent, agent_id) is None:
        raise HTTPException(404, 'No such agent.')
    return await invoke(wallet.attach, agent_id, payload.attached)


class SecurityCode(BaseModel):
    code: SecretStr

@router.post('/security-code')
async def security_code(payload: SecurityCode):
    return await invoke(wallet.set_cvv, payload.code.get_secret_value())
