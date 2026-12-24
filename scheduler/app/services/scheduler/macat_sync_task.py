"""每日随机时间执行 macat.vip 软件版本自动同步的定时任务。"""
from __future__ import annotations

from datetime import datetime

from loguru import logger
from sqlalchemy import select

from common.db.macat_sync_schema import ensure_macat_sync_tables
from common.db.redis_client import DistributedLock
from common.db.session import async_session_maker
from common.models.macat_sync import MacatSyncConfig
from common.services.macat_sync_service import (
    compute_next_random_run_at,
    run_sync_for_owner,
)


class MacatSyncTaskService:
    """按用户配置的每日随机时间窗口执行 macat.vip 软件版本检测与通知。"""

    LOCK_KEY = "macat_software_sync:runner"
    LOCK_TTL = 1800

    async def execute(self, *, force: bool = False) -> None:
        lock = DistributedLock(self.LOCK_KEY, expire=self.LOCK_TTL)
        acquired = False
        try:
            acquired = await lock.acquire(blocking=False)
        except Exception as exc:
            logger.warning(f"[Mac软件同步] 获取 Redis 锁异常（跳过本轮）: {exc}")
            return

        if not acquired:
            return

        try:
            async with async_session_maker() as session:
                await ensure_macat_sync_tables(session)
                configs = list(
                    (
                        await session.execute(
                            select(MacatSyncConfig).where(MacatSyncConfig.enabled == True)  # noqa: E712
                        )
                    )
                    .scalars()
                    .all()
                )
                now = datetime.now()
                for cfg in configs:
                    if cfg.next_run_at is None:
                        cfg.next_run_at = compute_next_random_run_at(
                            cfg.schedule_start_hour, cfg.schedule_end_hour, now=now
                        )
                        await session.commit()
                        logger.info(
                            f"[Mac软件同步] owner={cfg.owner_id} 已安排随机执行时间: {cfg.next_run_at}"
                        )
                        if not force:
                            continue

                    if not force and now < cfg.next_run_at:
                        continue

                    # 到点后立即把下次执行时间推进到明天的随机时间，防止重复触发
                    next_day_run = compute_next_random_run_at(
                        cfg.schedule_start_hour,
                        cfg.schedule_end_hour,
                        now=now,
                        force_tomorrow=True,
                    )
                    cfg.next_run_at = next_day_run
                    await session.commit()

                    logger.info(
                        f"[Mac软件同步] owner={cfg.owner_id} 开始执行定时同步，下次随机时间: {next_day_run}"
                    )
                    try:
                        res = await run_sync_for_owner(
                            session, cfg.owner_id, trigger_type="scheduled", dry_run=False
                        )
                        logger.info(
                            f"[Mac软件同步] owner={cfg.owner_id} 执行完成: {res.get('summary')}"
                        )
                    except Exception as exc:
                        logger.exception(f"[Mac软件同步] owner={cfg.owner_id} 执行失败: {exc}")
        finally:
            try:
                await lock.release()
            except Exception:
                pass


macat_sync_task_service = MacatSyncTaskService()
