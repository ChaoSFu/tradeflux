from sqlalchemy import Column, Date, Float, Integer, String, UniqueConstraint

from ..database import Base


class PopularityStockDaily(Base):
    """东方财富个股人气前 200 的逐日快照。"""

    __tablename__ = "popularity_stock_daily"
    __table_args__ = (
        UniqueConstraint("date", "rank", name="uq_popularity_date_rank"),
        UniqueConstraint("date", "stock_code", name="uq_popularity_date_stock"),
    )

    id = Column(Integer, primary_key=True)
    date = Column(Date, nullable=False)
    stock_code = Column(String(10), nullable=False, index=True)
    stock_name = Column(String(50), nullable=False)
    market = Column(String(5))
    rank = Column(Integer, nullable=False)
    amount = Column(Float)
    pct_change = Column(Float)
    turnover_rate = Column(Float)
    sector_code = Column(String(20))
    sector_name = Column(String(100))
