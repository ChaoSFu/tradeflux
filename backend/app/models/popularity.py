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


class PopularityStockSectorDaily(Base):
    """只记录采集当日的题材与主板块；未匹配名称没有伪造的 BK 代码。"""

    __tablename__ = "popularity_stock_sector_daily"
    __table_args__ = (UniqueConstraint("trade_date", "stock_code", "membership_key",
                                       name="uq_popularity_membership"),)

    id = Column(Integer, primary_key=True)
    trade_date = Column(Date, nullable=False, index=True)
    stock_code = Column(String(10), nullable=False)
    membership_key = Column(String(180), nullable=False)
    sector_code = Column(String(20))
    sector_name = Column(String(150), nullable=False)
    sector_type = Column(String(16), nullable=False)
    is_primary = Column(Boolean, nullable=False)
    is_watched = Column(Boolean, nullable=False)
    source = Column(String(32), nullable=False)
    captured_at = Column(DateTime(timezone=True), nullable=False)


class PopularityQuoteDaily(Base):
    """人气模块专用的局部终值。成交额单位：元。"""

    __tablename__ = "popularity_quote_daily"

    trade_date = Column(Date, primary_key=True)
    stock_code = Column(String(10), primary_key=True)
    pct_change = Column(Float)
    amount = Column(Float)
    turnover_rate = Column(Float)
    is_settled = Column(Boolean, nullable=False)
    source = Column(String(32), nullable=False)
    captured_at = Column(DateTime(timezone=True), nullable=False)


class PopularityRequestDaily(Base):
    """请求发出前持久化占额；失败也占额，共享冷却拦截不占额。"""

    __tablename__ = "popularity_request_daily"

    trade_date = Column(Date, primary_key=True)
    kind = Column(String(10), primary_key=True)
    calls = Column(Integer, nullable=False, default=0)
    window_calls = Column(Integer, nullable=False, default=0)
    last_sent_at = Column(DateTime(timezone=True))
    status = Column(String(16), nullable=False)
    reason = Column(String(160))
