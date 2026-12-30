"""单向只读同步新加坡服务器实盘 SQLite 快照至本地镜像文件（不锁实盘、不暴露端口、不打印密钥）。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from dotenv import dotenv_values

from .config import DATA_DIR, ENV_PATH, PROJECT_ROOT

VPS_MIRROR_DB = DATA_DIR / "vps_live_mirror.sqlite3"
REMOTE_DB = "/srv/market-structure-lab/funding_snipe_monitor/data/monitor.sqlite3"
REMOTE_TMP = "/tmp/funding_snipe_snapshot.sqlite3"

CS_MOM_MIRROR_DB = PROJECT_ROOT / "cs_mom_live" / "data" / "vps_dryrun_mirror.sqlite3"
CS_MOM_REMOTE_DB = "/srv/market-structure-lab/cs_mom_live/data/cs_mom_live.sqlite3"
CS_MOM_REMOTE_TMP = "/tmp/cs_mom_dryrun_snapshot.sqlite3"

CS_MOM_LIVE_MIRROR_DB = PROJECT_ROOT / "cs_mom_live" / "data" / "vps_cs_mom_live_mirror.sqlite3"
CS_MOM_LIVE_REMOTE_DB = "/srv/market-structure-lab/cs_mom_live/data/cs_mom_real.sqlite3"
CS_MOM_LIVE_REMOTE_TMP = "/tmp/cs_mom_real_snapshot.sqlite3"

ZEC_SIM_MIRROR_DB = PROJECT_ROOT / "zec_micro_sim" / "data" / "vps_zec_micro_mirror.sqlite3"
ZEC_SIM_REMOTE_DB = "/srv/market-structure-lab/zec_micro_sim/data/zec_micro_sim.sqlite3"
ZEC_SIM_REMOTE_TMP = "/tmp/zec_micro_sim_snapshot.sqlite3"

ZEC_LIVE_MIRROR_DB = PROJECT_ROOT / "zec_micro_sim" / "data" / "vps_zec_micro_live_mirror.sqlite3"
ZEC_LIVE_REMOTE_DB = "/srv/market-structure-lab/zec_micro_sim/data/zec_micro_live.sqlite3"
ZEC_LIVE_REMOTE_TMP = "/tmp/zec_micro_live_snapshot.sqlite3"

MULTI_MM_SIM_MIRROR_DB = PROJECT_ROOT / "multi_mm_sim" / "data" / "vps_multi_mm_mirror.sqlite3"
MULTI_MM_SIM_REMOTE_DB = "/srv/market-structure-lab/multi_mm_sim/data/multi_mm_sim.sqlite3"
MULTI_MM_SIM_REMOTE_TMP = "/tmp/multi_mm_sim_snapshot.sqlite3"

DONCHIAN_MIRROR_DB = PROJECT_ROOT / "donchian_short_live" / "data" / "vps_donchian_mirror.sqlite3"
DONCHIAN_REMOTE_DB = "/srv/market-structure-lab/donchian_short_live/data/donchian_short_live.sqlite3"
DONCHIAN_REMOTE_TMP = "/tmp/donchian_short_snapshot.sqlite3"

PAIRS_SIM_MIRROR_DB = PROJECT_ROOT / "pairs_micro_sim" / "data" / "vps_pairs_micro_mirror.sqlite3"
PAIRS_SIM_REMOTE_DB = "/srv/market-structure-lab/pairs_micro_sim/data/pairs_micro_sim.sqlite3"
PAIRS_SIM_REMOTE_TMP = "/tmp/pairs_micro_sim_snapshot.sqlite3"

ETH_PULSE_MIRROR_DB = PROJECT_ROOT / "eth_pulse_live" / "data" / "vps_eth_pulse_mirror.sqlite3"
ETH_PULSE_REMOTE_DB = "/srv/market-structure-lab/eth_pulse_live/data/eth_pulse_live.sqlite3"
ETH_PULSE_REMOTE_TMP = "/tmp/eth_pulse_live_snapshot.sqlite3"

H3B_MR_MIRROR_DB = PROJECT_ROOT / "h3b_mr_live" / "data" / "vps_h3b_mr_mirror.sqlite3"
H3B_MR_REMOTE_DB = "/srv/market-structure-lab/h3b_mr_live/data/h3b_mr_live.sqlite3"
H3B_MR_REMOTE_TMP = "/tmp/h3b_mr_live_snapshot.sqlite3"

SPOT_VHB_MIRROR_DB = PROJECT_ROOT / "spot_vhb_live" / "data" / "vps_spot_vhb_live_mirror.sqlite3"
SPOT_VHB_REMOTE_DB = "/srv/market-structure-lab/spot_vhb_live/data/spot_vhb_live.sqlite3"
SPOT_VHB_REMOTE_TMP = "/tmp/spot_vhb_live_snapshot.sqlite3"


def _atomic_replace(tmp_local: Path, out_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        p = Path(str(out_path) + suffix)
        if p.exists():
            p.unlink(missing_ok=True)
    shutil.move(str(tmp_local), str(out_path))


def _sync_batch_with_paramiko(targets: list[tuple[str, str, Path, bool]]) -> list[Path | None]:
    """在单次 SSH/SFTP 连接内一次性备份并压缩打包全部远端 SQLite 快照，单次下载后本地原子替换。"""
    import paramiko  # type: ignore

    env = dotenv_values(ENV_PATH) if ENV_PATH.is_file() else {}
    host = env.get("VULYR_IP")
    user = env.get("VULYR_UN")
    pw = env.get("VULYR_PW")
    port = int(env.get("VULYR_P") or 22)
    if not (host and user and pw):
        raise RuntimeError("本地 .env 缺少新加坡服务器连接配置（VULYR_IP / VULYR_UN / VULYR_PW）。")

    spec = [
        {"idx": i, "remote_db": remote_db, "optional": optional}
        for i, (remote_db, _remote_tmp, _out_path, optional) in enumerate(targets)
    ]
    spec_b64 = base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")

    remote_script = (
        "import base64, json, os, shutil, sqlite3, sys, tarfile, tempfile\n"
        f"items = json.loads(base64.b64decode('{spec_b64}').decode('utf-8'))\n"
        "workdir = tempfile.mkdtemp(prefix='msl_sync_')\n"
        "bundle = f'/tmp/msl_vps_sync_{os.getpid()}.tar.gz'\n"
        "try:\n"
        "    with tarfile.open(bundle, 'w:gz', compresslevel=6) as tf:\n"
        "        for it in items:\n"
        "            src_path = it['remote_db']\n"
        "            if not os.path.isfile(src_path):\n"
        "                if it['optional']:\n"
        "                    continue\n"
        "                raise FileNotFoundError(f'missing required db: {src_path}')\n"
        "            snap_path = os.path.join(workdir, f\"{it['idx']}.sqlite3\")\n"
        "            src = sqlite3.connect(src_path, timeout=10)\n"
        "            dst = sqlite3.connect(snap_path)\n"
        "            try:\n"
        "                src.backup(dst)\n"
        "            finally:\n"
        "                dst.close()\n"
        "                src.close()\n"
        "            tf.add(snap_path, arcname=f\"{it['idx']}.sqlite3\")\n"
        "            os.remove(snap_path)\n"
        "    print(bundle)\n"
        "except Exception:\n"
        "    if os.path.exists(bundle):\n"
        "        os.remove(bundle)\n"
        "    raise\n"
        "finally:\n"
        "    shutil.rmtree(workdir, ignore_errors=True)\n"
    )
    script_b64 = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    remote_cmd = (
        "cd /srv/market-structure-lab && "
        f".venv/bin/python -c \"import base64; exec(base64.b64decode('{script_b64}').decode('utf-8'))\""
    )

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    remote_bundle = ""
    synced: list[Path | None] = [None] * len(targets)
    try:
        client.connect(hostname=host, port=port, username=user, password=pw, timeout=15)
        _, out, err = client.exec_command(remote_cmd, timeout=45)
        rc = out.channel.recv_exit_status()
        stdout_text = out.read().decode("utf-8", "ignore").strip()
        if rc != 0 or not stdout_text:
            err_msg = err.read().decode("utf-8", "ignore").strip()
            raise RuntimeError(f"远端批量快照打包失败 (rc={rc}): {err_msg or stdout_text}")
        remote_bundle = stdout_text.splitlines()[-1].strip()

        with tempfile.TemporaryDirectory(prefix="msl_sync_local_") as local_tmp_dir:
            local_bundle = Path(local_tmp_dir) / "bundle.tar.gz"
            sftp = client.open_sftp()
            try:
                sftp.get(remote_bundle, str(local_bundle))
            finally:
                sftp.close()

            with tarfile.open(local_bundle, "r:gz") as tf:
                members = {m.name: m for m in tf.getmembers() if m.isfile()}
                for i, (_remote_db, _remote_tmp, out_path, optional) in enumerate(targets):
                    member_name = f"{i}.sqlite3"
                    member = members.get(member_name)
                    if member is None:
                        if optional:
                            synced[i] = None
                            continue
                        raise RuntimeError(f"压缩快照缺少必选库: {out_path.name}")
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_local = out_path.with_suffix(".sqlite3.tmp")
                    src_f = tf.extractfile(member)
                    assert src_f is not None
                    with src_f, open(tmp_local, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    _atomic_replace(tmp_local, out_path)
                    synced[i] = out_path
    finally:
        if remote_bundle:
            try:
                client.exec_command(f"rm -f {remote_bundle}", timeout=8)
            except Exception:
                pass
        client.close()
    return synced


def _sync_with_paramiko(out_path: Path) -> Path:
    res = _sync_batch_with_paramiko([(REMOTE_DB, REMOTE_TMP, out_path, False)])[0]
    assert res is not None
    return res


def sync_all_vps_snapshots(
    funding_out: Path = VPS_MIRROR_DB,
    cs_mom_out: Path = CS_MOM_MIRROR_DB,
    multi_mm_sim_out: Path = MULTI_MM_SIM_MIRROR_DB,
    donchian_out: Path = DONCHIAN_MIRROR_DB,
    pairs_sim_out: Path = PAIRS_SIM_MIRROR_DB,
    eth_pulse_out: Path = ETH_PULSE_MIRROR_DB,
    h3b_mr_out: Path = H3B_MR_MIRROR_DB,
    cs_mom_live_out: Path = CS_MOM_LIVE_MIRROR_DB,
    spot_vhb_out: Path = SPOT_VHB_MIRROR_DB,
) -> tuple[Path, Path, Path | None, Path | None, Path | None, Path | None, Path | None, Path | None, Path | None]:
    """一次连接同时拉取新加坡 6 个实盘（资费反空 / ETH 1m脉冲 / H3b 4h均值回归 / 截面动量 / 1h破位纯空 / 现货价值维持）+ 3 个模拟盘（截面动量 / 6币轻量做市 / 12对配对）只读快照。"""
    try:
        import paramiko  # noqa: F401
        res = _sync_batch_with_paramiko(
            [
                (REMOTE_DB, REMOTE_TMP, funding_out, False),
                (CS_MOM_REMOTE_DB, CS_MOM_REMOTE_TMP, cs_mom_out, False),
                (MULTI_MM_SIM_REMOTE_DB, MULTI_MM_SIM_REMOTE_TMP, multi_mm_sim_out, True),
                (DONCHIAN_REMOTE_DB, DONCHIAN_REMOTE_TMP, donchian_out, True),
                (PAIRS_SIM_REMOTE_DB, PAIRS_SIM_REMOTE_TMP, pairs_sim_out, True),
                (ETH_PULSE_REMOTE_DB, ETH_PULSE_REMOTE_TMP, eth_pulse_out, True),
                (H3B_MR_REMOTE_DB, H3B_MR_REMOTE_TMP, h3b_mr_out, True),
                (CS_MOM_LIVE_REMOTE_DB, CS_MOM_LIVE_REMOTE_TMP, cs_mom_live_out, True),
                (SPOT_VHB_REMOTE_DB, SPOT_VHB_REMOTE_TMP, spot_vhb_out, True),
            ]
        )
        return res[0], res[1], res[2], res[3], res[4], res[5], res[6], res[7], res[8]  # type: ignore[return-value]
    except ImportError:
        proc = subprocess.run(
            [
                "uv", "run", "--with", "paramiko", "python", "-m",
                "funding_snipe_monitor.vps_sync", "--all",
                str(funding_out), str(cs_mom_out), str(multi_mm_sim_out), str(donchian_out),
                str(pairs_sim_out), str(eth_pulse_out), str(h3b_mr_out), str(cs_mom_live_out),
                str(spot_vhb_out),
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-240:]
            raise RuntimeError(f"同步新加坡快照失败: {detail}")
        return (
            funding_out,
            cs_mom_out,
            (multi_mm_sim_out if multi_mm_sim_out.is_file() else None),
            (donchian_out if donchian_out.is_file() else None),
            (pairs_sim_out if pairs_sim_out.is_file() else None),
            (eth_pulse_out if eth_pulse_out.is_file() else None),
            (h3b_mr_out if h3b_mr_out.is_file() else None),
            (cs_mom_live_out if cs_mom_live_out.is_file() else None),
            (spot_vhb_out if spot_vhb_out.is_file() else None),
        )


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
    if len(sys.argv) >= 2 and sys.argv[1] == "--all":
        f_out = Path(sys.argv[2]) if len(sys.argv) > 2 else VPS_MIRROR_DB
        c_out = Path(sys.argv[3]) if len(sys.argv) > 3 else CS_MOM_MIRROR_DB
        m_out = Path(sys.argv[4]) if len(sys.argv) > 4 else MULTI_MM_SIM_MIRROR_DB
        d_out = Path(sys.argv[5]) if len(sys.argv) > 5 else DONCHIAN_MIRROR_DB
        p_out = Path(sys.argv[6]) if len(sys.argv) > 6 else PAIRS_SIM_MIRROR_DB
        e_out = Path(sys.argv[7]) if len(sys.argv) > 7 else ETH_PULSE_MIRROR_DB
        h_out = Path(sys.argv[8]) if len(sys.argv) > 8 else H3B_MR_MIRROR_DB
        cml_out = Path(sys.argv[9]) if len(sys.argv) > 9 else CS_MOM_LIVE_MIRROR_DB
        sv_out = Path(sys.argv[10]) if len(sys.argv) > 10 else SPOT_VHB_MIRROR_DB
        p1, p2, p3, p4, p5, p6, p7, p8, p9 = _sync_batch_with_paramiko(
            [
                (REMOTE_DB, REMOTE_TMP, f_out, False),
                (CS_MOM_REMOTE_DB, CS_MOM_REMOTE_TMP, c_out, False),
                (MULTI_MM_SIM_REMOTE_DB, MULTI_MM_SIM_REMOTE_TMP, m_out, True),
                (DONCHIAN_REMOTE_DB, DONCHIAN_REMOTE_TMP, d_out, True),
                (PAIRS_SIM_REMOTE_DB, PAIRS_SIM_REMOTE_TMP, p_out, True),
                (ETH_PULSE_REMOTE_DB, ETH_PULSE_REMOTE_TMP, e_out, True),
                (H3B_MR_REMOTE_DB, H3B_MR_REMOTE_TMP, h_out, True),
                (CS_MOM_LIVE_REMOTE_DB, CS_MOM_LIVE_REMOTE_TMP, cml_out, True),
                (SPOT_VHB_REMOTE_DB, SPOT_VHB_REMOTE_TMP, sv_out, True),
            ]
        )
        m_msg = f", {p3.name} ({p3.stat().st_size}B)" if p3 else ", multi_mm_sim(skipped)"
        d_msg = f", {p4.name} ({p4.stat().st_size}B)" if p4 else ", donchian(skipped)"
        p_msg = f", {p5.name} ({p5.stat().st_size}B)" if p5 else ", pairs_sim(skipped)"
        e_msg = f", {p6.name} ({p6.stat().st_size}B)" if p6 else ", eth_pulse(skipped)"
        h_msg = f", {p7.name} ({p7.stat().st_size}B)" if p7 else ", h3b_mr(skipped)"
        cml_msg = f", {p8.name} ({p8.stat().st_size}B)" if p8 else ", cs_mom_live(skipped)"
        sv_msg = f", {p9.name} ({p9.stat().st_size}B)" if p9 else ", spot_vhb(skipped)"
        print(
            f"OK: {p1.name} ({p1.stat().st_size}B), "  # type: ignore[union-attr]
            f"{p2.name} ({p2.stat().st_size}B){m_msg}{d_msg}{p_msg}{e_msg}{h_msg}{cml_msg}{sv_msg}"  # type: ignore[union-attr]
        )
    else:
        target = Path(sys.argv[1]) if len(sys.argv) > 1 else VPS_MIRROR_DB
        p = _sync_with_paramiko(target)
        print(f"OK: {p} ({p.stat().st_size} bytes)")
