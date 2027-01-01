"""The backup inside a running daemon: the ModuleRuntime the core drives (harness/modules.py)."""

from __future__ import annotations

from harness.modules import ModuleRuntime

from .service import BackupService


class BackupRuntime(ModuleRuntime):
    """The service exists whenever the module is present (a manual backup works); ``backup.enabled`` schedules it."""

    def __init__(self, manager, module):
        super().__init__(manager, module)
        self.service = BackupService(manager.cfg, manager.db, lambda: manager.modules.backup_participant())

    def init(self) -> None:
        self.manager.maintenance.status_extras["backup"] = self.service.status
        self.service.seed_participant()

    def start(self) -> None:
        self.service.start()

    async def stop(self) -> None:
        await self.service.stop()

    def status(self) -> dict:
        backup = self.service.last_backup
        return {"last_success_at": backup.get("ok_at"), "bytes": backup.get("bytes", 0)}

    def metrics(self, out, db) -> None:
        backup = self.service.last_backup
        if backup.get("ok_at"):
            out.metric("harness_backup_last_success_timestamp_seconds", "gauge", "Last successful backup.",
                       [({}, backup["ok_at"])])
            out.metric("harness_backup_size_bytes", "gauge", "Size of the last backup.",
                       [({}, backup.get("bytes", 0))])


def doctor(report, cfg) -> None:
    """Called by `python -m harness.doctor` once the daemon is known to answer."""
    if getattr(report, "not_started", False):
        return
    import httpx

    from harness.modules import local_owner
    data_dir = getattr(cfg, "data_dir", None)   # the daemon answers local callers only with its local owner token
    headers = {local_owner.HEADER: local_owner.read_token(data_dir)} if data_dir else {}
    try:
        backup = httpx.get(f"http://127.0.0.1:{cfg.port}/maintenance", timeout=60, headers=headers).json().get("backup") or {}
    except (httpx.HTTPError, ValueError):
        return
    from .member_key import KEY_FILE
    path, missing = backup.get("path") or "", backup.get("missing")     # None: the last one was made before backups had it
    if backup.get("error"):
        report.warn("Backups", f"the last one failed: {backup['error']}")
    if missing:
        report.warn("Backups", f"{path} is incomplete. It lacks: {', '.join(missing)}")
    elif backup.get("enabled") and not backup.get("error"):
        (report.ok if backup.get("ok_at") else report.warn)(
            "Backups", path or "no backup yet (the first runs 5 minutes after start)")
    if "member_key_path" in backup and (backup.get("enabled") or KEY_FILE in (missing or ())):
        from pathlib import Path
        from .member_key import WARNING
        key = backup["member_key_path"]
        if key and Path(key).is_file():
            report.warn("Member key backup", f"{key}. {WARNING}")
        elif key or missing is None or KEY_FILE in missing:     # otherwise no member's key is stored
            report.warn("Member key backup", "No key copy available; members may need to re-add their API keys.")
