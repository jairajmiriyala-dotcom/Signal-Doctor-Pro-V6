"""Deterministic evidence, regime and profit-zone helpers. Outputs are not probabilities."""
from datetime import datetime
from statistics import mean, pstdev

def validate_candles(candles, signal_time=None):
    issues=[]; seen=set(); accepted=[]; previous=None
    for i,c in enumerate(candles or []):
        try:
            ts=str(c['timestamp']); o=float(c['open']); h=float(c['high']); l=float(c['low']); close=float(c['close'])
            if not all(x==x and abs(x)<1e15 for x in [o,h,l,close]): raise ValueError('non-finite OHLC')
            if min(o,h,l,close)<=0: raise ValueError('non-positive OHLC')
            if h < max(o,close,l) or l > min(o,close,h): raise ValueError('invalid OHLC bounds')
            parsed=datetime.fromisoformat(ts.replace('Z','+00:00'))
            if ts in seen: raise ValueError('duplicate timestamp')
            if previous is not None and parsed <= previous: raise ValueError('out-of-order timestamp')
            if signal_time:
                st=datetime.fromisoformat(str(signal_time).replace('Z','+00:00'))
                if parsed < st: raise ValueError('pre-signal candle excluded')
            seen.add(ts); previous=parsed
            accepted.append({'timestamp':ts,'open':o,'high':h,'low':l,'close':close,'volume':float(c.get('volume') or 0)})
        except Exception as exc:
            issues.append({'index':i,'issue':str(exc)})
    return {'status':'VALID' if not issues and accepted else ('PARTIAL' if accepted else 'INVALID'),'input_count':len(candles or []),'accepted_count':len(accepted),'rejected_count':len(issues),'issues':issues[:100],'candles':accepted}

def classify_regime(candles):
    closes=[float(c['close']) for c in (candles or []) if c.get('close') is not None]
    if len(closes)<20: return {'status':'INSUFFICIENT_DATA','regime':'UNKNOWN','required_candles':20,'received_candles':len(closes),'score_semantics':'RULE_BASED_NOT_PROBABILITY'}
    fast=mean(closes[-5:]); slow=mean(closes[-20:]); returns=[closes[i]/closes[i-1]-1 for i in range(1,len(closes)) if closes[i-1]>0]
    vol=pstdev(returns[-19:]) if len(returns)>=2 else 0.0; drift=fast/slow-1 if slow else 0.0
    regime='RANGE' if abs(drift)<0.0015 else ('UPTREND' if drift>0 else 'DOWNTREND')
    volatility='HIGH' if vol>0.012 else ('MEDIUM' if vol>0.004 else 'LOW')
    return {'status':'CLASSIFIED','regime':regime,'volatility':volatility,'fast_sma':round(fast,4),'slow_sma':round(slow,4),'drift_pct':round(drift*100,4),'realized_volatility_pct':round(vol*100,4),'score_semantics':'RULE_BASED_NOT_PROBABILITY'}

def profit_zones(direction, entry, stop_loss, target1, target2=None):
    d=str(direction).upper()
    if d not in {'LONG','SHORT'}: raise ValueError('direction must be LONG or SHORT')
    entry=float(entry); stop=float(stop_loss); t1=float(target1); t2=float(target2) if target2 is not None else None
    if min(entry,stop,t1)<=0 or entry==stop: raise ValueError('positive prices and distinct entry/stop required')
    risk=abs(entry-stop)
    if (d=='LONG' and not (stop<entry<t1)) or (d=='SHORT' and not (t1<entry<stop)): raise ValueError('price levels do not match direction')
    pad=risk*0.10
    return {'status':'CALCULATED','direction':d,'entry_zone':[round(entry-pad,4),round(entry+pad,4)],'invalidation':stop,'target1_zone':[round(t1-pad,4),round(t1+pad,4)],'target2_zone':([round(t2-pad,4),round(t2+pad,4)] if t2 is not None else None),'risk_per_unit':round(risk,4),'reward_risk_t1':round(abs(t1-entry)/risk,3),'method':'LEVEL_DERIVED_RULES','probability_claim':False,'note':'Zones are derived from supplied signal levels; they are not learned price forecasts.'}
