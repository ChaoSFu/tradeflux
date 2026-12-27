from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..services.popularity_service import get_popularity_overview, get_popularity_stock

router = APIRouter(prefix="/popularity", tags=["popularity"])


@router.get("/overview")
def popularity_overview(db: Session = Depends(get_db)):
    return get_popularity_overview(db)


@router.get("/stocks/{code}")
def popularity_stock(code: str, db: Session = Depends(get_db)):
    row = get_popularity_stock(db, code)
    if row is None:
        raise HTTPException(status_code=404, detail="暂无人气榜记录")
    return row
