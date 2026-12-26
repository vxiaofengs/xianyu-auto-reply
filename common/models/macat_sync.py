"""macat.vip 软件版本自动同步数据模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from common.db.base_class import Base


class MacatSyncConfig(Base):
    """macat.vip 自动同步配置（按用户维度一条）。"""

    __tablename__ = "xy_macat_sync_config"
    __table_args__ = (
        UniqueConstraint("owner_id", name="uk_macat_sync_config_owner"),
        {"comment": "macat.vip 软件版本自动同步配置表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True, comment="主键ID")
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, comment="所属用户ID")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否启用每日随机定时同步")
    macat_username: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="macat.vip 登录账号")
    macat_password: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="macat.vip 登录密码")
    macat_cookie: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="缓存的 macat.vip 登录 Cookie")
    cookie_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="Cookie 更新时间")
    schedule_start_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=9, comment="每日随机执行起始小时(0-23)")
    schedule_end_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=18, comment="每日随机执行结束小时(1-24)")
    sync_description_version: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="保留字段"
    )
    notify_channel_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True, comment="通知渠道ID（空表示发送给所有已启用渠道）"
    )
    ark_api_key: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="火山方舟豆包生图 API Key"
    )
    ark_model: Mapped[str] = mapped_column(
        String(128), nullable=False, default="doubao-seedream-3-0-t2i-250415", comment="豆包生图模型或接入点ID"
    )
    ark_base_url: Mapped[str] = mapped_column(
        String(255), nullable=False, default="https://ark.cn-beijing.volces.com/api/v3", comment="火山方舟 API Base URL"
    )
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="下次随机计划执行时间")
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="上次执行时间")
    last_run_status: Mapped[str] = mapped_column(String(32), nullable=False, default="idle", comment="上次执行状态")
    last_run_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="上次执行摘要")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MacatItemMapping(Base):
    """商品与 macat.vip 软件的同步映射及最近检测状态。"""

    __tablename__ = "xy_macat_item_mappings"
    __table_args__ = (
        UniqueConstraint("owner_id", "item_id", name="uk_macat_item_mapping_owner_item"),
        {"comment": "商品与 macat.vip 软件同步映射表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True, comment="主键ID")
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, comment="所属用户ID")
    item_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True, comment="闲鱼商品ID")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, comment="是否参与自动同步")
    search_keyword: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="自定义搜索关键词(留空自动提取)")
    macat_post_url: Mapped[str] = mapped_column(String(500), nullable=False, default="", comment="最近匹配或指定的 macat.vip 文章链接")
    macat_post_title: Mapped[str] = mapped_column(String(500), nullable=False, default="", comment="最近匹配的文章标题")
    last_detected_version: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="最近检测到的最新版本号")
    last_download_url: Mapped[str] = mapped_column(String(1000), nullable=False, default="", comment="最近检测到的网盘下载地址")
    last_download_pwd: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="最近检测到的提取码/密码")
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="最近成功同步时间")
    last_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", comment="最近状态")
    last_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="最近状态说明")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MacatSyncLog(Base):
    """macat.vip 软件版本同步日志表。"""

    __tablename__ = "xy_macat_sync_logs"
    __table_args__ = {"comment": "macat.vip 软件版本同步日志表"}

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True, comment="主键ID")
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, comment="所属用户ID")
    batch_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True, comment="执行批次ID")
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False, default="scheduled", comment="触发方式: scheduled/manual/single")
    item_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True, comment="闲鱼商品ID")
    item_title: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="商品标题")
    old_version: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="更新前版本号")
    new_version: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="抓取到的最新版本号")
    old_title: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="更新前商品标题")
    new_title: Mapped[str] = mapped_column(String(255), nullable=False, default="", comment="更新后商品标题")
    download_url: Mapped[str] = mapped_column(String(1000), nullable=False, default="", comment="最新下载地址")
    download_pwd: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="提取码/密码")
    pan_type: Mapped[str] = mapped_column(String(32), nullable=False, default="", comment="网盘类型")
    card_updated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否已更新卡券")
    xianyu_synced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否已同步到闲鱼")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="skipped", comment="结果: updated/up_to_date/skipped/failed")
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="详细说明或错误信息")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), index=True)
