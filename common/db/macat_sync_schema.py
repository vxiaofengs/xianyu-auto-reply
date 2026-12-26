"""macat.vip 软件版本同步表结构初始化（进程内幂等缓存）。"""
from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from common.db.session import async_engine
from common.models.macat_sync import MacatItemMapping, MacatSyncConfig, MacatSyncLog

_TABLES_ENSURED = False
_INIT_LOCK = asyncio.Lock()


async def ensure_macat_sync_tables(session: AsyncSession) -> None:
    """确保 macat.vip 同步相关的 3 张表与定时任务记录存在（每进程仅执行一次）。"""
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return

    async with _INIT_LOCK:
        if _TABLES_ENSURED:
            return

        async with async_engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: MacatSyncConfig.__table__.create(sync_conn, checkfirst=True)
            )
            await conn.run_sync(
                lambda sync_conn: MacatItemMapping.__table__.create(sync_conn, checkfirst=True)
            )
            await conn.run_sync(
                lambda sync_conn: MacatSyncLog.__table__.create(sync_conn, checkfirst=True)
            )

        # 幂等补充后续新增的配置列
        extra_cols = [
            ("notify_channel_id", "BIGINT NULL COMMENT '通知渠道ID（空表示发送给所有已启用渠道）'"),
            ("ark_api_key", "VARCHAR(255) NOT NULL DEFAULT '' COMMENT '火山方舟豆包生图 API Key'"),
            ("ark_model", "VARCHAR(128) NOT NULL DEFAULT 'doubao-seedream-3-0-t2i-250415' COMMENT '豆包生图模型或接入点ID'"),
            ("ark_base_url", "VARCHAR(255) NOT NULL DEFAULT 'https://ark.cn-beijing.volces.com/api/v3' COMMENT '火山方舟 API Base URL'"),
        ]
        for col_name, col_ddl in extra_cols:
            col_check = await session.execute(
                text(
                    """
                    SELECT COUNT(*) FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = 'xy_macat_sync_config'
                      AND COLUMN_NAME = :col_name
                    """
                ),
                {"col_name": col_name},
            )
            if (col_check.scalar() or 0) == 0:
                await session.execute(
                    text(f"ALTER TABLE xy_macat_sync_config ADD COLUMN {col_name} {col_ddl}")
                )

        await session.execute(
            text(
                """
                INSERT INTO xy_scheduled_tasks (task_code, task_name, interval_seconds, enabled, description)
                VALUES (
                    'macat_software_sync',
                    'Mac软件版本自动同步',
                    60,
                    1,
                    '每天在随机时间点从 macat.vip 抓取软件最新版本与网盘地址，自动更新卡券并发送消息提醒'
                ) AS new_row
                ON DUPLICATE KEY UPDATE
                    task_name = new_row.task_name,
                    description = new_row.description
                """
            )
        )
        await session.commit()
        _TABLES_ENSURED = True
