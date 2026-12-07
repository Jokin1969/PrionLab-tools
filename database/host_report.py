"""What the APPLICATION container itself uses — memory and disk.

Railway bills the app's memory and its volume too, not only the database's.
This read-only report says how much of the container's memory is real
process memory (cannot be capped without risking a restart) and how much is
file cache (the kernel gives it back under a memory limit), and which
folders and files fill the data volume.
"""
from __future__ import annotations

import os
import time

import config


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read()
    except Exception:
        return ""


def _mb(n) -> float:
    return round((n or 0) / 1048576, 1)


def memory() -> dict:
    out: dict = {}
    cur = _read("/sys/fs/cgroup/memory.current").strip()            # cgroup v2
    stat_txt = _read("/sys/fs/cgroup/memory.stat")
    lim = _read("/sys/fs/cgroup/memory.max").strip()
    if not cur:                                                     # cgroup v1
        cur = _read("/sys/fs/cgroup/memory/memory.usage_in_bytes").strip()
        stat_txt = _read("/sys/fs/cgroup/memory/memory.stat")
        lim = _read("/sys/fs/cgroup/memory/memory.limit_in_bytes").strip()
    stat = {}
    for line in stat_txt.splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            stat[k] = int(v)
    if cur.isdigit():
        out["container_mb"] = _mb(int(cur))
    if stat:
        out["process_memory_mb"] = _mb(stat.get("anon", stat.get("rss", 0)))
        out["file_cache_mb"] = _mb(stat.get("file", stat.get("cache", 0)))
        out["kernel_mb"] = _mb(stat.get("kernel", 0) or stat.get("slab", 0))
    if lim.isdigit() and int(lim) < 1 << 50:
        out["limit_mb"] = _mb(int(lim))
    procs = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        status = _read(f"/proc/{pid}/status")
        rss = next((int(l.split()[1]) * 1024 for l in status.splitlines() if l.startswith("VmRSS:")), 0)
        if rss < 20 * 1048576:
            continue
        cmd = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()[:70]
        procs.append({"pid": int(pid), "rss_mb": _mb(rss), "cmd": cmd})
    out["processes"] = sorted(procs, key=lambda p: -p["rss_mb"])[:12]
    return out


def disk(root: str | None = None, budget_s: float = 12.0) -> dict:
    root = root or config.DATA_DIR
    out: dict = {"root": root}
    try:
        st = os.statvfs(root)
        out["volume_total_mb"] = _mb(st.f_blocks * st.f_frsize)
        out["volume_used_mb"] = _mb((st.f_blocks - st.f_bfree) * st.f_frsize)
    except Exception as exc:
        out["error"] = str(exc)[:120]
        return out
    t0 = time.monotonic()
    by_dir: dict = {}
    biggest: list = []
    n = 0
    for base, dirs, files in os.walk(root):
        rel = os.path.relpath(base, root)
        top = "." if rel == "." else rel.split(os.sep)[0]
        for f in files:
            try:
                sz = os.lstat(os.path.join(base, f)).st_size
            except OSError:
                continue
            n += 1
            d = by_dir.setdefault(top, {"mb": 0, "files": 0})
            d["mb"] += sz
            d["files"] += 1
            if sz > 50 * 1048576:
                biggest.append((sz, os.path.join(rel, f)))
        if time.monotonic() - t0 > budget_s:
            out["partial"] = True
            break
    out["files"] = n
    out["folders"] = sorted(({"name": k, "mb": _mb(v["mb"]), "files": v["files"]} for k, v in by_dir.items()),
                            key=lambda x: -x["mb"])[:15]
    out["biggest_files"] = [{"mb": _mb(sz), "path": p} for sz, p in sorted(biggest, reverse=True)[:15]]
    return out


def build() -> dict:
    return {"memory": memory(), "disk": disk()}


def as_text(h: dict) -> str:
    m, d = h.get("memory") or {}, h.get("disk") or {}
    L = ["", "── Aplicación (contenedor de PrionLab Tools) ──",
         f"Memoria del contenedor: {m.get('container_mb', '?')} MB"
         f" · de procesos: {m.get('process_memory_mb', '?')} MB"
         f" · caché de ficheros: {m.get('file_cache_mb', '?')} MB"
         + (f" · límite: {m['limit_mb']} MB" if m.get("limit_mb") else " · sin límite")]
    for p in m.get("processes") or []:
        L.append(f"  proceso {p['pid']}: {p['rss_mb']} MB  {p['cmd']}")
    L.append(f"Volumen {d.get('root')}: {d.get('volume_used_mb', '?')} MB usados de {d.get('volume_total_mb', '?')} MB"
             f" · {d.get('files', '?')} ficheros" + (" (recuento parcial)" if d.get("partial") else ""))
    for f in d.get("folders") or []:
        L.append(f"  carpeta {f['name']}: {f['mb']} MB ({f['files']} ficheros)")
    for f in d.get("biggest_files") or []:
        L.append(f"  fichero {f['mb']} MB  {f['path']}")
    return "\n".join(L)
