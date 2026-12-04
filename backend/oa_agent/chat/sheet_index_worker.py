"""进程内表格索引线程池：上传后异步建 DuckDB/Parquet 索引。"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from oa_agent.chat.attachment_store import read_upload
from oa_agent.chat.sheet_index import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_READY,
    STATUS_RUNNING,
    STATUS_SKIPPED,
    build_index,
    is_indexable_filename,
)
from oa_agent.db.models import ExportFile
from oa_agent.executor.export_store import ExportStore

log = logging.getLogger(__name__)


class SheetIndexWorker:
    def __init__(
        self,
        *,
        data_dir: Path,
        session_factory: sessionmaker[Session],
        export_store_factory: Callable[[], ExportStore],
        max_workers: int = 2,
    ):
        self.data_dir = Path(data_dir)
        self.session_factory = session_factory
        self.export_store_factory = export_store_factory
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="sheet-index")
        self._lock = threading.Lock()
        self._stopped = False

    def start(self) -> None:
        log.info("SheetIndexWorker started workers=%s", self._pool._max_workers)

    def stop(self, timeout: float = 5.0) -> None:
        self._stopped = True
        self._pool.shutdown(wait=False, cancel_futures=True)

    def enqueue(self, *, tenant_id: str, file_id: str) -> None:
        if self._stopped:
            return
        self._pool.submit(self._run_one, tenant_id, file_id)

    def enqueue_after_upload(
        self,
        *,
        tenant_id: str,
        file_id: str,
        filename: str,
        mark_pending: bool = True,
    ) -> str | None:
        """返回初始 index_status；非表格返回 skipped。"""
        if not is_indexable_filename(filename):
            if mark_pending:
                self._set_status(tenant_id, file_id, STATUS_SKIPPED)
            return STATUS_SKIPPED
        if mark_pending:
            self._set_status(tenant_id, file_id, STATUS_PENDING)
        self.enqueue(tenant_id=tenant_id, file_id=file_id)
        return STATUS_PENDING

    def _set_status(
        self,
        tenant_id: str,
        file_id: str,
        status: str,
        *,
        error: str | None = None,
        row_count: int | None = None,
        sheet_names: list[str] | None = None,
        dataset_path: str | None = None,
    ) -> None:
        with self.session_factory() as db:
            with db.begin():
                row = db.execute(
                    sa.select(ExportFile).where(
                        ExportFile.tenant_id == tenant_id,
                        ExportFile.file_id == file_id,
                    )
                ).scalar_one_or_none()
                if row is None:
                    return
                row.index_status = status
                row.index_error = error
                if row_count is not None:
                    row.row_count = row_count
                if sheet_names is not None:
                    row.sheet_names_json = sheet_names
                if dataset_path is not None:
                    row.dataset_path = dataset_path

    def _run_one(self, tenant_id: str, file_id: str) -> None:
        if self._stopped:
            return
        self._set_status(tenant_id, file_id, STATUS_RUNNING)
        try:
            with self.session_factory() as db:
                row = db.execute(
                    sa.select(ExportFile).where(
                        ExportFile.tenant_id == tenant_id,
                        ExportFile.file_id == file_id,
                    )
                ).scalar_one_or_none()
                if row is None:
                    return
                meta = {
                    "filename": row.filename or "",
                    "storage": row.storage or "",
                    "object_key": row.object_key or "",
                    "sha256": row.sha256 or "",
                }
            store = self.export_store_factory()
            raw = read_upload(store, meta["storage"], meta["object_key"], meta["sha256"])
            result = build_index(
                data_dir=self.data_dir,
                tenant_id=tenant_id,
                file_id=file_id,
                filename=meta["filename"],
                raw=raw,
            )
            self._set_status(
                tenant_id,
                file_id,
                result.status,
                error=result.error,
                row_count=result.row_count,
                sheet_names=result.sheet_names,
                dataset_path=result.dataset_rel or None,
            )
            if result.status == STATUS_READY:
                log.info("sheet index ready file_id=%s rows=%s", file_id, result.row_count)
            else:
                log.warning("sheet index %s file_id=%s err=%s", result.status, file_id, result.error)
        except Exception as exc:  # noqa: BLE001
            log.exception("sheet index worker failed file_id=%s", file_id)
            self._set_status(tenant_id, file_id, STATUS_FAILED, error=f"{type(exc).__name__}: {exc}"[:500])


_WORKER: SheetIndexWorker | None = None


def get_sheet_index_worker() -> SheetIndexWorker | None:
    return _WORKER


def bind_sheet_index_worker(worker: SheetIndexWorker | None) -> None:
    global _WORKER
    _WORKER = worker
