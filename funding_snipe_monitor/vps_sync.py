"""单向只读同步新加坡服务器实盘 SQLite 快照至本地镜像文件（不锁实盘、不暴露端口、不打印密钥）。"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

from dotenv import dotenv_values

from .config import DATA_DIR, ENV_PATH, PROJECT_ROOT

VPS_MIRROR_DB = DATA_DIR / "vps_live_mirror.sqlite3"
REMOTE_DB = "/srv/market-structure-lab/funding_snipe_monitor/data/monitor.sqlite3"
REMOTE_TMP = "/tmp/funding_snipe_snapshot.sqlite3"


def _sync_with_paramiko(out_path: Path) -> Path:
    import paramiko  # type: ignore

    env = dotenv_values(ENV_PATH) if ENV_PATH.is_file() else {}
    host = env.get("VULYR_IP")
    user = env.get("VULYR_UN")
    pw = env.get("VULYR_PW")
    port = int(env.get("VULYR_P") or 22)
    if not (host and user and pw):
        raise RuntimeError("本地 .env 缺少新加坡服务器连接配置（VULYR_IP / VULYR_UN / VULYR_PW）。")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_local = out_path.with_suffix(".sqlite3.tmp")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(hostname=host, port=port, username=user, password=pw, timeout=15)
        backup_cmd = (
            "cd /srv/market-structure-lab && .venv/bin/python -c "
            f"\"import sqlite3; "
            f"src=sqlite3.connect('{REMOTE_DB}', timeout=10); "
            f"dst=sqlite3.connect('{REMOTE_TMP}'); "
            f"src.backup(dst); dst.close(); src.close()\""
        )
        _, out, err = client.exec_command(backup_cmd, timeout=15)
        rc = out.channel.recv_exit_status()
        if rc != 0:
            err_msg = err.read().decode("utf-8", "ignore").strip()
            raise RuntimeError(f"远端快照生成失败 (rc={rc}): {err_msg}")

        sftp = client.open_sftp()
        try:
            sftp.get(REMOTE_TMP, str(tmp_local))
        finally:
            sftp.close()
        client.exec_command(f"rm -f {REMOTE_TMP}", timeout=8)
    finally:
        client.close()

    # 原子替换本地镜像文件（先清理可能残留的 WAL/SHM 避免读脏缓存）
    for suffix in ("-wal", "-shm"):
        p = Path(str(out_path) + suffix)
        if p.exists():
            p.unlink(missing_ok=True)
    shutil.move(str(tmp_local), str(out_path))
    return out_path


def sync_vps_snapshot(out_path: Path = VPS_MIRROR_DB) -> Path:
    """拉取新加坡实盘数据库只读快照。若当前环境未装 paramiko，自动通过 uv 临时环境执行。"""
    try:
        import paramiko  # noqa: F401
        return _sync_with_paramiko(out_path)
    except ImportError:
        proc = subprocess.run(
            ["uv", "run", "--with", "paramiko", "python", "-m", "funding_snipe_monitor.vps_sync", str(out_path)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=45,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-240:]
            raise RuntimeError(f"同步新加坡快照失败: {detail}")
        return out_path


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else VPS_MIRROR_DB
    p = _sync_with_paramiko(target)
    print(f"OK: {p} ({p.stat().st_size} bytes)")
