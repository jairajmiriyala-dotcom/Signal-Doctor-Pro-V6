from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.core.security import current_user
from app.core.intelligence_engines import validate_candles, classify_regime, profit_zones
router=APIRouter(prefix='/intelligence',tags=['Intelligence Engines'])
class CandleEvidence(BaseModel):
    candles:list[dict]=Field(default_factory=list,max_length=5000)
    signal_time:str|None=None
class ZoneRequest(BaseModel):
    direction:str
    entry:float=Field(gt=0)
    stop_loss:float=Field(gt=0)
    target1:float=Field(gt=0)
    target2:float|None=Field(default=None,gt=0)
@router.post('/evidence/validate')
def evidence(payload:CandleEvidence,user=Depends(current_user)):
    return validate_candles(payload.candles,payload.signal_time)
@router.post('/market-regime/classify')
def market_regime(payload:CandleEvidence,user=Depends(current_user)):
    checked=validate_candles(payload.candles,payload.signal_time)
    if checked['accepted_count']<20:
        return {'status':'INSUFFICIENT_DATA','evidence':{k:v for k,v in checked.items() if k!='candles'},'regime':{'regime':'UNKNOWN'}}
    return {'evidence_status':checked['status'],'evidence_count':checked['accepted_count'],'regime':classify_regime(checked['candles'])}
@router.post('/profit-zones/estimate')
def zones(payload:ZoneRequest,user=Depends(current_user)):
    try:return profit_zones(payload.direction,payload.entry,payload.stop_loss,payload.target1,payload.target2)
    except ValueError as exc:raise HTTPException(422,str(exc))
