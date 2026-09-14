"""Advertise runtime effort support so an older backend cannot silently ignore Auto."""
from fastapi import APIRouter
router = APIRouter(prefix='/api/models', tags=['models'])

@router.get('/effort-capabilities')
async def capabilities():
    return {'auto': True, 'levels': ['low', 'medium', 'high', 'xhigh', 'max'], 'scope': 'task', 'applies': 'next_request'}
