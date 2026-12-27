from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String, UniqueConstraint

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


class PopularityArchive(Base):
    """只登记成功归档的来源；存量日未经复核没有这条元数据。"""

    __tablename__ = "popularity_archive"

    date = Column(Date, primary_key=True)
    captured_at = Column(DateTime(timezone=True), nullable=False)
    close_confirmed = Column(Boolean, nullable=False)
    source = Column(String(32), nullable=False)
