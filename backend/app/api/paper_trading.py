"""Paper-only execution simulator. It never submits orders to a broker."""
from datetime import datetime, timezone
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from app.db.database import SessionLocal
from app.db.models import PaperWallet, PaperOrder, PaperPosition, PaperLedgerEntry
from app.core.security import current_user

router = APIRouter(prefix="/paper", tags=["Paper Trading"])
INITIAL_BALANCE = 100000.0
FEE_RATE = 0.0003       # configurable simulator estimate; not a broker tariff
SLIPPAGE_BPS = 2.0      # 2 basis points adverse execution assumption

class PlaceOrder(BaseModel):
    symbol: str = Field(min_length=1, max_length=40)
    direction: str
    quantity: int = Field(gt=0, le=1000000)
    reference_price: float = Field(gt=0)
    client_order_id: str | None = Field(default=None, max_length=96)
    price_source: str = Field(default="MANUAL_REFERENCE", max_length=32)

class ClosePosition(BaseModel):
    reference_price: float = Field(gt=0)
    quantity: int | None = Field(default=None, gt=0)
    price_source: str = Field(default="MANUAL_REFERENCE", max_length=32)

def _wallet(db, uid):
    wallet = db.scalar(select(PaperWallet).where(PaperWallet.owner_uid == uid))
    if wallet:
        return wallet
    wallet = PaperWallet(id=uuid4().hex, owner_uid=uid, initial_balance=INITIAL_BALANCE, cash_balance=INITIAL_BALANCE)
    db.add(wallet)
    db.flush()
    db.add(PaperLedgerEntry(id=uuid4().hex, owner_uid=uid, wallet_id=wallet.id, entry_type="INITIAL_CREDIT", amount=INITIAL_BALANCE, balance_after=INITIAL_BALANCE, description="Initial virtual paper-trading balance"))
    db.flush()
    return wallet

def _position_dict(p):
    sign = 1 if p.direction == "LONG" else -1
    unrealized = (p.last_price - p.average_entry) * p.quantity * sign
    return {"id":p.id,"symbol":p.symbol,"direction":p.direction,"quantity":p.quantity,"average_entry":round(p.average_entry,4),"last_price":round(p.last_price,4),"used_margin":round(p.used_margin,2),"unrealized_pnl":round(unrealized,2),"realized_pnl":round(p.realized_pnl,2),"status":p.status,"opened_at":p.opened_at}

@router.get("/wallet")
def wallet_summary(user=Depends(current_user)):
    with SessionLocal() as db:
        w = _wallet(db, user["uid"])
        positions = db.scalars(select(PaperPosition).where(PaperPosition.owner_uid==user["uid"], PaperPosition.status=="OPEN")).all()
        used = sum(p.used_margin for p in positions)
        unrealized = sum((p.last_price-p.average_entry)*p.quantity*(1 if p.direction=="LONG" else -1) for p in positions)
        db.commit()
        return {"wallet_id":w.id,"currency":"INR","initial_balance":round(w.initial_balance,2),"cash_balance":round(w.cash_balance,2),"used_margin":round(used,2),"available_balance":round(w.cash_balance-used,2),"unrealized_pnl":round(unrealized,2),"equity":round(w.cash_balance+unrealized,2),"mode":"PAPER_ONLY"}

@router.post("/orders")
def place_order(payload: PlaceOrder, user=Depends(current_user)):
    direction = payload.direction.upper().strip()
    if direction not in {"LONG","SHORT"}:
        raise HTTPException(422,"direction must be LONG or SHORT")
    symbol = payload.symbol.upper().strip()
    with SessionLocal() as db:
        if payload.client_order_id:
            old = db.scalar(select(PaperOrder).where(PaperOrder.owner_uid==user["uid"], PaperOrder.client_order_id==payload.client_order_id))
            if old:
                return {"id":old.id,"status":old.status,"fill_price":old.fill_price,"idempotent_replay":True}
        w = _wallet(db,user["uid"])
        fill = payload.reference_price * (1 + SLIPPAGE_BPS/10000 if direction=="LONG" else 1 - SLIPPAGE_BPS/10000)
        notional = fill * payload.quantity
        fee = notional * FEE_RATE
        open_positions = db.scalars(select(PaperPosition).where(PaperPosition.owner_uid==user["uid"],PaperPosition.status=="OPEN")).all()
        used = sum(p.used_margin for p in open_positions)
        if w.cash_balance-used < notional+fee:
            raise HTTPException(409,"Insufficient paper buying power")
        oid=uuid4().hex
        order=PaperOrder(id=oid,owner_uid=user["uid"],client_order_id=payload.client_order_id,symbol=symbol,direction=direction,quantity=payload.quantity,order_type="MARKET",reference_price=payload.reference_price,fill_price=fill,notional=notional,fee=fee,status="FILLED",price_source=payload.price_source)
        pos=PaperPosition(id=uuid4().hex,owner_uid=user["uid"],symbol=symbol,direction=direction,quantity=payload.quantity,average_entry=fill,last_price=fill,used_margin=notional)
        w.cash_balance -= fee
        db.add_all([order,pos])
        db.add(PaperLedgerEntry(id=uuid4().hex,owner_uid=user["uid"],wallet_id=w.id,order_id=oid,position_id=pos.id,entry_type="OPEN_FEE",amount=-fee,balance_after=w.cash_balance,description=f"Paper {direction} {symbol}: simulated fee"))
        try: db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409,"Duplicate client_order_id")
        return {"order_id":oid,"position_id":pos.id,"status":"FILLED","symbol":symbol,"direction":direction,"quantity":payload.quantity,"reference_price":payload.reference_price,"fill_price":round(fill,4),"slippage_bps":SLIPPAGE_BPS,"fee":round(fee,2),"execution":"SIMULATED_NOT_SENT_TO_BROKER"}

class MarkPrice(BaseModel):
    symbol: str = Field(min_length=1, max_length=40)
    price: float = Field(gt=0)
    price_source: str = Field(default="MANUAL_REFERENCE", max_length=32)

@router.post("/mark")
def mark_to_market(payload: MarkPrice, user=Depends(current_user)):
    symbol=payload.symbol.upper().strip()
    with SessionLocal() as db:
        rows=db.scalars(select(PaperPosition).where(PaperPosition.owner_uid==user["uid"],PaperPosition.symbol==symbol,PaperPosition.status=="OPEN")).all()
        for p in rows:
            p.last_price=payload.price
        db.commit()
        return {"symbol":symbol,"updated_positions":len(rows),"mark_price":payload.price,"price_source":payload.price_source,"note":"Mark-to-market only; this does not execute an order."}

@router.get("/positions")
def positions(user=Depends(current_user)):
    with SessionLocal() as db:
        rows=db.scalars(select(PaperPosition).where(PaperPosition.owner_uid==user["uid"],PaperPosition.status=="OPEN").order_by(PaperPosition.opened_at.desc())).all()
        return [_position_dict(p) for p in rows]

@router.post("/positions/{position_id}/close")
def close_position(position_id: str, payload: ClosePosition, user=Depends(current_user)):
    with SessionLocal() as db:
        p=db.scalar(select(PaperPosition).where(PaperPosition.id==position_id,PaperPosition.owner_uid==user["uid"],PaperPosition.status=="OPEN"))
        if not p: raise HTTPException(404,"Open paper position not found")
        qty=payload.quantity or p.quantity
        if qty>p.quantity: raise HTTPException(422,"Close quantity exceeds open quantity")
        w=_wallet(db,user["uid"])
        sign=1 if p.direction=="LONG" else -1
        exit_price=payload.reference_price*(1-SLIPPAGE_BPS/10000 if p.direction=="LONG" else 1+SLIPPAGE_BPS/10000)
        pnl=(exit_price-p.average_entry)*qty*sign
        fee=exit_price*qty*FEE_RATE
        released=p.used_margin*(qty/p.quantity)
        net=pnl-fee
        w.cash_balance += net
        p.realized_pnl += net
        p.quantity -= qty
        p.used_margin=max(0.0,p.used_margin-released)
        p.last_price=payload.reference_price
        if p.quantity==0:
            p.status="CLOSED"
            p.closed_at=datetime.now(timezone.utc)
        db.add(PaperLedgerEntry(id=uuid4().hex,owner_uid=user["uid"],wallet_id=w.id,position_id=p.id,entry_type="CLOSE_SETTLEMENT",amount=net,balance_after=w.cash_balance,description=f"Paper close {qty} {p.symbol}; gross P&L {pnl:.2f}; fee {fee:.2f}"))
        db.commit()
        return {"position_id":p.id,"status":p.status,"closed_quantity":qty,"remaining_quantity":p.quantity,"exit_fill_price":round(exit_price,4),"gross_pnl":round(pnl,2),"fee":round(fee,2),"net_pnl":round(net,2),"cash_balance":round(w.cash_balance,2)}

@router.get("/orders")
def orders(limit:int=Query(default=100,ge=1,le=500),user=Depends(current_user)):
    with SessionLocal() as db:
        rows=db.scalars(select(PaperOrder).where(PaperOrder.owner_uid==user["uid"]).order_by(PaperOrder.created_at.desc()).limit(limit)).all()
        return [{"id":o.id,"symbol":o.symbol,"direction":o.direction,"quantity":o.quantity,"order_type":o.order_type,"reference_price":o.reference_price,"fill_price":o.fill_price,"fee":o.fee,"status":o.status,"price_source":o.price_source,"created_at":o.created_at} for o in rows]

@router.get("/ledger")
def ledger(limit:int=Query(default=200,ge=1,le=1000),user=Depends(current_user)):
    with SessionLocal() as db:
        rows=db.scalars(select(PaperLedgerEntry).where(PaperLedgerEntry.owner_uid==user["uid"]).order_by(PaperLedgerEntry.created_at.desc()).limit(limit)).all()
        return [{"id":x.id,"entry_type":x.entry_type,"amount":x.amount,"balance_after":x.balance_after,"description":x.description,"created_at":x.created_at} for x in rows]
