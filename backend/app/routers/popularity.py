from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..services.popularity_service import get_dated_popularity, get_popularity_overview, get_popularity_stock

router = APIRouter(prefix="/popularity", tags=["popularity"])


@router.get("/overview")
def popularity_overview(as_of: date | None = None, db: Session = Depends(get_db)):
    return get_dated_popularity(db, as_of)


@router.get("/summary")
def popularity_summary(as_of: date, db: Session = Depends(get_db)):
    data = get_popularity_overview(db, as_of=as_of, include_stocks=False, allow_stale=False)
    return {key: data.get(key) for key in ("date", "effects", "new_count", "exit_count", "close_confirmed",
                                          "target_feedback", "core_premium", "sector_moves")}


@router.get("/stocks/{code}")
def popularity_stock(code: str, db: Session = Depends(get_db)):
    row = get_popularity_stock(db, code)
    if row is None:
        raise HTTPException(status_code=404, detail="暂无人气榜记录")
    return row
