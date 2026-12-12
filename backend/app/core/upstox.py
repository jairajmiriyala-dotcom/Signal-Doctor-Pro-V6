"""Small, bounded Upstox V3 REST client. Keep access tokens on the backend only."""
from urllib.parse import quote
import requests
from fastapi import HTTPException
from app.config import settings

def _headers():
    if not settings.upstox_access_token:
        raise HTTPException(503, "Upstox is not configured on the backend")
    return {"Accept":"application/json", "Authorization":f"Bearer {settings.upstox_access_token}"}

def intraday_candles(instrument_key: str, unit: str="minutes", interval: int=1):
    if unit not in {"minutes", "hours", "days"}: raise HTTPException(422,"Invalid candle unit")
    if not 1 <= interval <= 300: raise HTTPException(422,"Interval must be 1..300")
    url=f"{settings.upstox_base_url}/v3/historical-candle/intraday/{quote(instrument_key,safe='')}/{unit}/{interval}"
    try:
        r=requests.get(url,headers=_headers(),timeout=(4,15)); r.raise_for_status(); data=r.json()
        candles=data.get("data",{}).get("candles",[])
        return {"provider":"UPSTOX_V3","instrument_key":instrument_key,"unit":unit,"interval":interval,"candles":[{"timestamp":c[0],"open":c[1],"high":c[2],"low":c[3],"close":c[4],"volume":c[5],"open_interest":c[6] if len(c)>6 else 0} for c in candles],"count":len(candles)}
    except requests.HTTPError as e:
        raise HTTPException(502,f"Upstox returned HTTP {e.response.status_code}")
    except requests.RequestException:
        raise HTTPException(502,"Upstox market-data request failed")

def full_quotes(instrument_keys: list[str]):
    if not instrument_keys or len(instrument_keys)>500: raise HTTPException(422,"Provide 1..500 instrument keys")
    url=f"{settings.upstox_base_url}/v3/market-quote/quotes"
    try:
        r=requests.get(url,headers=_headers(),params={"instrument_key":",".join(instrument_keys)},timeout=(4,15)); r.raise_for_status(); return r.json()
    except requests.HTTPError as e: raise HTTPException(502,f"Upstox returned HTTP {e.response.status_code}")
    except requests.RequestException: raise HTTPException(502,"Upstox quote request failed")
