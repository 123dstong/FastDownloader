"""备份 FastDownloader 项目：源码 + 产物 + 版本说明。

用法:
    python backup.py                          # 创建带时间戳的备份
    python backup.py --label v2               # 打版本标签（如 v2）
    python backup.py --note "说明文字"        # 附版本说明
    python backup.py --keep 5                 # 只保留最近 5 份
    python backup.py --no-artifacts           # 不备份 exe/zip 等大产物
    python backup.py --list                   # 列出所有备份
"""
import argparse
import datetime
import json
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUP_ROOT = HERE.parent / "FastDownloader_backups"
STAMP = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

# 需要备份的源码/文档
SOURCE_ITEMS = [
    "main.py", "models.py", "downloader.py", "gui.py", "speedtest.py",
    "rawhttp.py", "mirror.py", "sources.py",
    "netdisk.py", "netdisk_cookies.py", "browser_cookies.py", "login_window.py",
    "mydrive.py", "mydrive_window.py", "mydrive_speed.py",
    "build.py", "make_icon.py", "make_portable.py", "package.py", "backup.py",
    "verify_backup.py", "tag_versions.py",
    "smoke_gui.py", "test_live_netdisk.py", "check_netdisk.py", "verify_build.py",
    "verify_installer.py",
    "FastDownloader.iss", "requirements.txt", "README.md", "执行方案.md",
    "启动.bat", "运行.ps1", "运行测试.bat", "运行测速.bat",
    ".gitignore", "tests",
]
# 产物（可选）
ARTIFACT_ITEMS = [
    "build/icon.ico",
    "dist/FastDownloader-1.0.0-portable.zip",
    "dist/FastDownloader",
    "installer/FastDownloader-Setup-1.0.0.exe",
]
# 排除的中间文件
EXCLUDE_DIRS = {"__pycache__", "work", ".pytest_cache", ".mypy_cache"}
EXCLUDE_SUFFIX = {".pyc", ".pyo", ".log"}


def _ignore(dirname: str, names: list) -> set:
    skip = set()
    for n in names:
        p = Path(dirname) / n
        if p.is_dir() and n in EXCLUDE_DIRS:
            skip.add(n)
        elif p.is_file() and p.suffix in EXCLUDE_SUFFIX:
            skip.add(n)
    return skip


def collect(with_artifacts: bool) -> tuple:
    files, dirs, missing = [], [], []
    items = list(SOURCE_ITEMS)
    if with_artifacts:
        items += ARTIFACT_ITEMS
    for rel in items:
        src = HERE / rel
        if not src.exists():
            missing.append(rel)
            continue
        if src.is_dir():
            dirs.append(rel)
        else:
            files.append(rel)
    return files, dirs, missing


def _next_label() -> str:
    """自动推断下一个版本号：v1, v2, v3..."""
    used = []
    for p in BACKUP_ROOT.glob("FastDownloader_*"):
        for part in p.name.split("_"):
            if part.startswith("v") and part[1:].isdigit():
                used.append(int(part[1:]))
    return f"v{max(used) + 1 if used else 1}"


def make_backup(with_artifacts: bool, keep: int, label: str = "",
                note: str = "") -> Path:
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    label = label or _next_label()
    name = f"FastDownloader_{label}_{STAMP}"
    out_dir = BACKUP_ROOT / name
    out_dir.mkdir(parents=True, exist_ok=True)

    files, dirs, missing = collect(with_artifacts)
    for rel in files:
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / rel, dst)
    for rel in dirs:
        shutil.copytree(HERE / rel, out_dir / rel, ignore=_ignore, dirs_exist_ok=True)

    # 各源码文件的 SHA256（便于对比两个版本差异）
    import hashlib
    hashes = {}
    for rel in sorted(files):
        try:
            data = (out_dir / rel).read_bytes()
            hashes[rel] = hashlib.sha256(data).hexdigest()[:16]
        except OSError:
            pass

    manifest = {
        "project": "FastDownloader",
        "label": label,
        "note": note,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "includes_artifacts": with_artifacts,
        "files": sorted(files),
        "dirs": sorted(dirs),
        "missing": missing,
        "sha256_16": hashes,
    }
    (out_dir / "BACKUP_MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 人类可读的版本说明
    readme = [
        f"# FastDownloader {label}",
        "",
        f"- 备份时间: {manifest['created']}",
        f"- 版本说明: {note or '(无)'}",
        f"- 包含产物: {'是' if with_artifacts else '否'}",
        f"- 文件数: {len(files)}，目录: {len(dirs)}，缺失: {missing or '无'}",
        "",
        "## 恢复方式",
        "",
        "```powershell",
        f'Copy-Item "{out_dir}\\*" "{HERE}\\" -Recurse -Force',
        "```",
        "",
        "或用 `python verify_backup.py` 验证备份可用性。",
    ]
    (out_dir / "备份说明.md").write_text("\n".join(readme), encoding="utf-8")

    # 源码快照 zip（便于单文件归档）
    zip_path = BACKUP_ROOT / f"{name}_source.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in out_dir.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(out_dir))

    prune(keep)
    return out_dir


def prune(keep: int) -> None:
    backups = sorted(
        (p for p in BACKUP_ROOT.glob("FastDownloader_*") if p.is_dir()),
        key=lambda p: p.name, reverse=True)
    for old in backups[keep:]:
        shutil.rmtree(old, ignore_errors=True)
        print(f"[prune] removed {old.name}")
    zips = sorted(BACKUP_ROOT.glob("FastDownloader_*_source.zip"),
                  key=lambda p: p.name, reverse=True)
    for old in zips[keep:]:
        old.unlink(missing_ok=True)


def list_backups() -> None:
    dirs = sorted((p for p in BACKUP_ROOT.glob("FastDownloader_*") if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    if not dirs:
        print("（还没有备份）")
        return
    print(f"{'版本目录':44s} {'大小MB':>8s}  说明")
    print("-" * 100)
    for d in dirs:
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1e6
        note = ""
        mf = d / "BACKUP_MANIFEST.json"
        if mf.exists():
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
                note = f"[{data.get('label', '?')}] {data.get('note', '')}"
            except Exception:
                pass
        print(f"{d.name:44s} {size:>8.1f}  {note}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=10, help="保留最近 N 份备份")
    ap.add_argument("--no-artifacts", action="store_true", help="不备份 exe/zip 等产物")
    ap.add_argument("--label", default="", help="版本标签，如 v2")
    ap.add_argument("--note", default="", help="版本说明")
    ap.add_argument("--list", action="store_true", help="列出所有备份")
    args = ap.parse_args()

    if args.list:
        list_backups()
        return 0

    out = make_backup(not args.no_artifacts, args.keep, args.label, args.note)
    size = sum(f.stat().st_size for f in out.rglob("*") if f.is_file())
    print("=" * 66)
    print(f"[OK] 备份完成: {out.name}")
    print(f"     大小  : {size/1e6:.2f} MB")
    print(f"     说明  : {args.note or '(无)'}")
    print(f"     清单  : {out.name}/BACKUP_MANIFEST.json")
    print(f"     zip   : {out.name}_source.zip")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    sys.exit(main())
