"""私有故障定位：发布版本登记、公开资源核对与压缩脚本源码反查。

设计边界（核对范围仅限本项目自建发布物和测试站点）：

* 私有映射随发布归档保存在内网目录，公开发布目录与实际静态响应中
  既没有外部 ``.map`` 文件，也没有内联 ``sourceMappingURL``。
* 故障清单（incident）记录浏览器实际出错的资源、当时公开站点给出的
  资源标识，以及私有定位得到的源码文件/行号。
* 同一发布回滚后重复提交的异常只保留一份该版本的定位结果；私有映射
  暂时取不到时定位状态为 unavailable，可事后恢复处理，旧记录保留
  提交当时的公开资源标识；确实没有匹配点时为 no_match（终态）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import sourcemap

router = APIRouter(prefix="/api/source-locate", tags=["私有故障定位"])

# 私有归档根目录（含映射与源码），不对外提供静态服务。
ARCHIVE_ROOT = Path(os.environ.get("SOURCE_LOCATE_ARCHIVE", "runtime/source-locate/archive"))
# 公开测试站点的发布目录（实际静态响应从这里读取）。
PUBLIC_ROOT = Path(os.environ.get("SOURCE_LOCATE_PUBLIC", "runtime/source-locate/public"))
# 故障清单数据库。
DB_PATH = Path(os.environ.get("SOURCE_LOCATE_DB", "runtime/source-locate/locate.sqlite3"))
HTTP_TIMEOUT = float(os.environ.get("SOURCE_LOCATE_HTTP_TIMEOUT", "5"))

MAPPING_SUFFIX = ".map"
INLINE_MARK = "sourceMappingURL=data:"
COMMENT_MARK = "sourceMappingURL="
MAP_MIME_PREFIX = "application/json"


# --------------------------------------------------------------------------- #
# 持久化
# --------------------------------------------------------------------------- #
def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS releases (
            id TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            created_at REAL NOT NULL,
            status TEXT NOT NULL,
            manifest TEXT NOT NULL,
            archive_dir TEXT NOT NULL,
            superseded_by TEXT,
            rolled_back_at REAL
        );
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY,
            release_id TEXT,
            public_url TEXT NOT NULL,
            resource_path TEXT NOT NULL,
            resource_sha256 TEXT,
            public_snapshot TEXT NOT NULL,
            line INTEGER NOT NULL,
            column INTEGER NOT NULL,
            message TEXT,
            arrival_phase TEXT NOT NULL DEFAULT 'before_rollback',
            status TEXT NOT NULL,
            locate_result TEXT,
            locate_message TEXT,
            created_at REAL NOT NULL,
            located_at REAL,
            UNIQUE(release_id, resource_path, line, column, arrival_phase)
        );
        """
    )
    return db


# --------------------------------------------------------------------------- #
# 文件与哈希工具
# --------------------------------------------------------------------------- #
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_manifest(staging_dir: Path) -> dict[str, Any]:
    manifest_path = staging_dir / "release-manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(422, "发布目录缺少 release-manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest.get("release_id") or not manifest.get("assets"):
        raise HTTPException(422, "发布清单缺少 release_id 或 assets")
    return manifest


def sync_public(archive_dir: Path, assets: list[dict[str, Any]]) -> None:
    """用归档发布树整体替换公开目录，保证公开内容就是该发布的内容。

    按整树镜像而非只复制清单内资产：这样连“遗留在公开目录、未进清单”的
    孤立映射文件也会如实出现在测试站点，供发布验收识别。
    """
    PUBLIC_ROOT.mkdir(parents=True, exist_ok=True)
    for child in PUBLIC_ROOT.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    source_root = archive_dir / "public"
    for source in source_root.rglob("*"):
        if not source.is_file():
            continue
        target = PUBLIC_ROOT / source.relative_to(source_root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


# --------------------------------------------------------------------------- #
# 公开资源核对：目录扫描与实际静态响应
# --------------------------------------------------------------------------- #
def scan_directory(root: Path) -> list[dict[str, Any]]:
    """扫描公开目录，逐项记录摘要以及独立/内联映射的可取得情况。"""
    items: list[dict[str, Any]] = []
    if not root.exists():
        return items
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        item: dict[str, Any] = {
            "path": rel,
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
            "has_inline_map": False,
            "map_reference": None,
            "map_file_present": False,
        }
        if path.suffix in (".js", ".mjs", ".css", ".html", ".htm"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if INLINE_MARK in text:
                item["has_inline_map"] = True
            for line in text.splitlines():
                stripped = line.strip()
                if COMMENT_MARK in stripped:
                    item["map_reference"] = stripped
                    item["map_file_present"] = (root / f"{rel}.map").is_file()
                    break
        if path.name.endswith(MAPPING_SUFFIX):
            item["is_map_file"] = True
        items.append(item)
    return items


def fetch_url(url: str) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "source-locate-acceptance/1"})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:  # noqa: S310
            return response.status, response.read(), response.headers.get("content-type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, b"", exc.headers.get("content-type", "")
    except urllib.error.URLError as exc:
        raise HTTPException(502, f"测试站点不可达：{exc.reason}") from exc


def join_url(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def probe_live_site(base_url: str, disk_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对公开目录里的每个资源发真实 HTTP 请求，再尝试取得其映射。"""
    live: list[dict[str, Any]] = []
    for item in disk_items:
        if item.get("is_map_file"):
            continue
        status, body, content_type = fetch_url(join_url(base_url, item["path"]))
        text = body.decode("utf-8", errors="replace")
        live_item: dict[str, Any] = {
            "path": item["path"],
            "status": status,
            "content_type": content_type,
            "sha256": hashlib.sha256(body).hexdigest() if status == 200 else None,
            "has_inline_map": INLINE_MARK in text,
            "map_reference": None,
            "map_url": join_url(base_url, f"{item['path']}.map"),
            "map_status": None,
            "map_served": False,
        }
        for line in text.splitlines():
            if COMMENT_MARK in line.strip():
                live_item["map_reference"] = line.strip()
                break
        map_status, map_body, map_type = fetch_url(live_item["map_url"])
        live_item["map_status"] = map_status
        # 仅当返回 200 且内容确为 JSON 映射时才算“实际提供了映射”。
        live_item["map_served"] = (
            map_status == 200
            and (MAP_MIME_PREFIX in map_type or _looks_like_sourcemap(map_body))
        )
        live.append(live_item)
    return live


def _looks_like_sourcemap(body: bytes) -> bool:
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(data, dict) and "mappings" in data and "sources" in data


def public_inventory(root: Path) -> dict[str, Any]:
    items = scan_directory(root)
    map_files = {item["path"] for item in items if item.get("is_map_file")}
    inline_maps = [item["path"] for item in items if item["has_inline_map"]]
    referenced_maps = {
        f"{item['path']}.map" for item in items if item["map_reference"] is not None
    }
    # 无引用的孤立映射：脚本里没有对应注释，但文件遗留在公开目录。
    orphan_maps = sorted(map_files - referenced_maps)
    return {
        "root": str(root),
        "resources": items,
        "map_files": sorted(map_files),
        "inline_maps": inline_maps,
        "map_references": [
            item["map_reference"] for item in items if item["map_reference"] is not None
        ],
        "orphan_map_files": orphan_maps,
        "publicly_available_map_count": len(map_files) + len(inline_maps),
    }


# --------------------------------------------------------------------------- #
# 私有定位
# --------------------------------------------------------------------------- #
def get_release(release_id: str) -> sqlite3.Row | None:
    with closing(connect()) as db:
        return db.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()


def find_asset(manifest: dict[str, Any], resource_path: str) -> dict[str, Any] | None:
    normalized = resource_path.lstrip("/")
    for asset in manifest["assets"]:
        if asset["public_path"] == normalized:
            return asset
    return None


def private_locate(
    release_row: sqlite3.Row, asset: dict[str, Any], line: int, column: int
) -> tuple[str, dict[str, Any] | None, str]:
    """返回 (状态, 定位结果, 说明)。

    * unavailable：私有映射文件暂时缺失，可稍后重试；
    * no_match：映射存在但没有任何段覆盖该位置（终态）；
    * located：成功反查到源码文件与行号。
    """
    archive_dir = Path(release_row["archive_dir"])
    map_rel = asset.get("map_path")
    if not map_rel:
        return "unavailable", None, "该资源在发布清单中没有登记私有映射"
    map_path = archive_dir / "private" / "maps" / map_rel
    if not map_path.is_file():
        return "unavailable", None, f"私有映射暂时取不到：{map_rel}"
    match = sourcemap.locate_in_file(map_path, line, column)
    if match is None:
        return "no_match", None, "私有映射中没有覆盖该位置的匹配点"
    result = {
        **match,
        "release_id": release_row["id"],
        "version": json.loads(release_row["manifest"])["version"],
        "map_path": map_rel,
    }
    return "located", result, "已定位到该版本内部源码"


def pick_release_for_resource(resource_path: str) -> sqlite3.Row | None:
    """按公开资源选择当前登记发布：优先当前已发布版本，再按时间回退。"""
    with closing(connect()) as db:
        rows = db.execute(
            "SELECT * FROM releases ORDER BY "
            "CASE status WHEN 'published' THEN 0 ELSE 1 END, created_at DESC"
        ).fetchall()
    normalized = resource_path.lstrip("/")
    for row in rows:
        manifest = json.loads(row["manifest"])
        if any(asset["public_path"] == normalized for asset in manifest["assets"]):
            return row
    return None


# --------------------------------------------------------------------------- #
# 接口契约
# --------------------------------------------------------------------------- #
class PublishPayload(BaseModel):
    staging_dir: str = Field(description="打包脚本生成的暂存发布目录（含 public/ 与 private/）")


class IncidentPayload(BaseModel):
    public_url: str = Field(min_length=1, description="浏览器实际请求资源的完整 URL")
    resource_path: str = Field(min_length=1, description="出错资源相对站点根的路径，如 /assets/source-workbench.js")
    line: int = Field(ge=1)
    column: int = Field(ge=0)
    message: str | None = None
    release_id: str | None = Field(default=None, description="可空；缺省时按资源所属发布推断")


# --------------------------------------------------------------------------- #
# 发布登记 / 回滚 / 验收
# --------------------------------------------------------------------------- #
@router.post("/releases")
def publish_release(payload: PublishPayload) -> dict[str, Any]:
    staging = Path(payload.staging_dir).resolve()
    if not staging.is_dir():
        raise HTTPException(422, f"暂存发布目录不存在：{staging}")
    manifest = load_manifest(staging)
    release_id = manifest["release_id"]
    archive_dir = (ARCHIVE_ROOT / release_id).resolve()

    with closing(connect()) as db, db:
        if db.execute("SELECT 1 FROM releases WHERE id=?", (release_id,)).fetchone():
            raise HTTPException(409, f"发布 {release_id} 已登记")
        db.execute(
            "UPDATE releases SET status='superseded', superseded_by=? WHERE status='published'",
            (release_id,),
        )
        if archive_dir.exists():
            shutil.rmtree(archive_dir)
        shutil.copytree(staging, archive_dir)
        db.execute(
            "INSERT INTO releases(id, version, created_at, status, manifest, archive_dir)"
            " VALUES (?,?,?,?,?,?)",
            (
                release_id,
                manifest["version"],
                time.time(),
                "published",
                json.dumps(manifest, ensure_ascii=False),
                str(archive_dir),
            ),
        )
    sync_public(archive_dir, manifest["assets"])
    return {"ok": True, "release_id": release_id, "public_root": str(PUBLIC_ROOT)}


@router.get("/releases")
def list_releases() -> dict[str, Any]:
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM releases ORDER BY created_at").fetchall()
    return {
        "items": [
            {
                "release_id": row["id"],
                "version": row["version"],
                "status": row["status"],
                "created_at": row["created_at"],
                "superseded_by": row["superseded_by"],
                "rolled_back_at": row["rolled_back_at"],
            }
            for row in rows
        ]
    }


@router.post("/releases/{release_id}/rollback")
def rollback_release(release_id: str) -> dict[str, Any]:
    with closing(connect()) as db, db:
        current = db.execute("SELECT * FROM releases WHERE id=?", (release_id,)).fetchone()
        if current is None:
            raise HTTPException(404, "发布不存在")
        if current["status"] != "published":
            raise HTTPException(409, "只有当前已发布的版本可以回滚")
        previous = db.execute(
            "SELECT * FROM releases WHERE status='superseded' "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if previous is None:
            raise HTTPException(409, "没有可回滚的上一发布")
        db.execute(
            "UPDATE releases SET status='rolled_back', rolled_back_at=? WHERE id=?",
            (time.time(), release_id),
        )
        db.execute(
            "UPDATE releases SET status='published', superseded_by=NULL WHERE id=?",
            (previous["id"],),
        )
        previous_manifest = json.loads(previous["manifest"])
        sync_public(Path(previous["archive_dir"]), previous_manifest["assets"])
    return {
        "ok": True,
        "rolled_back": release_id,
        "active_release": previous["id"],
        "public_root": str(PUBLIC_ROOT),
    }


@router.get("/releases/{release_id}/acceptance")
def release_acceptance(release_id: str) -> dict[str, Any]:
    """发布验收：归档发布树、公开目录与实际静态响应三处的映射可取得性。"""
    row = get_release(release_id)
    if row is None:
        raise HTTPException(404, "发布不存在")
    manifest = json.loads(row["manifest"])
    archive_dir = Path(row["archive_dir"])
    archived_public = public_inventory(archive_dir / "public")
    live_dir = public_inventory(PUBLIC_ROOT)

    checks = {
        "no_external_map_in_archive_public": len(archived_public["map_files"]) == 0,
        "no_inline_map_in_archive_public": len(archived_public["inline_maps"]) == 0,
        "no_external_map_in_live_dir": len(live_dir["map_files"]) == 0,
        "no_inline_map_in_live_dir": len(live_dir["inline_maps"]) == 0,
        "private_maps_archived": all(
            (archive_dir / "private" / "maps" / asset["map_path"]).is_file()
            for asset in manifest["assets"]
            if asset.get("map_path")
        ),
        "scripts_without_map_comment": all(
            item["map_reference"] is None
            for item in archived_public["resources"]
            if item["path"].endswith((".js", ".mjs"))
        ),
        # 验收必须覆盖“脚本没有映射注释、目录里却留有映射文件”的情形：
        # 公开树里任何无引用的 .map 都判定为不通过。
        "no_orphan_map_files": len(archived_public["orphan_map_files"]) == 0,
    }
    checks["passed"] = all(checks.values())
    return {
        "release_id": release_id,
        "version": manifest["version"],
        "checks": checks,
        "archived_public": archived_public,
        "live_directory": live_dir,
        "private_maps": [
            asset["map_path"] for asset in manifest["assets"] if asset.get("map_path")
        ],
    }


@router.get("/public-inventory")
def get_public_inventory(base_url: str | None = None) -> dict[str, Any]:
    """让发布人员核对公开站点实际提供了哪些资源。

    不传 base_url 时只扫描公开目录；传入测试站点地址时追加真实 HTTP 探测，
    并单独请求每个资源的 .map 以确认映射在实际响应中同样为零。
    """
    inventory = public_inventory(PUBLIC_ROOT)
    if base_url:
        inventory["base_url"] = base_url
        inventory["live_http"] = probe_live_site(base_url, inventory["resources"])
        inventory["live_map_served_count"] = sum(
            1 for item in inventory["live_http"] if item["map_served"]
        )
        inventory["live_inline_map_count"] = sum(
            1 for item in inventory["live_http"] if item["has_inline_map"]
        )
    return inventory


# --------------------------------------------------------------------------- #
# 故障清单
# --------------------------------------------------------------------------- #
def _incident_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "release_id": row["release_id"],
        "public_url": row["public_url"],
        "resource_path": row["resource_path"],
        "resource_sha256": row["resource_sha256"],
        "public_snapshot": json.loads(row["public_snapshot"]),
        "line": row["line"],
        "column": row["column"],
        "message": row["message"],
        "arrival_phase": row["arrival_phase"],
        "status": row["status"],
        "locate_result": json.loads(row["locate_result"]) if row["locate_result"] else None,
        "locate_message": row["locate_message"],
        "created_at": row["created_at"],
        "located_at": row["located_at"],
    }


@router.post("/incidents")
def submit_incident(payload: IncidentPayload) -> dict[str, Any]:
    normalized_path = payload.resource_path.lstrip("/")
    snapshot = public_inventory(PUBLIC_ROOT)
    public_item = next(
        (item for item in snapshot["resources"] if item["path"] == normalized_path), None
    )
    resource_sha = public_item["sha256"] if public_item else None

    release_row = None
    if payload.release_id:
        release_row = get_release(payload.release_id)
        if release_row is None:
            raise HTTPException(404, f"发布不存在：{payload.release_id}")
    if release_row is None:
        release_row = pick_release_for_resource(normalized_path)

    status = "unavailable"
    locate_result: dict[str, Any] | None = None
    locate_message = "私有映射暂时取不到，可稍后重试"
    if release_row is not None:
        manifest = json.loads(release_row["manifest"])
        asset = find_asset(manifest, normalized_path)
        if asset is None:
            locate_message = "当前发布清单不含该资源，无法定位"
        else:
            status, locate_result, locate_message = private_locate(
                release_row, asset, payload.line, payload.column
            )

    # 到达阶段：异常所属发布已经回滚/被取代，说明记录在回滚后才到达。
    arrival_phase = (
        "after_rollback"
        if release_row is not None and release_row["status"] != "published"
        else "before_rollback"
    )

    with closing(connect()) as db, db:
        # 同一异常在同一到达阶段重复提交：只保留一份该版本的定位结果。
        existing = None
        if release_row is not None:
            existing = db.execute(
                "SELECT * FROM incidents WHERE release_id=? AND resource_path=? "
                "AND line=? AND column=? AND arrival_phase=?",
                (
                    release_row["id"],
                    normalized_path,
                    payload.line,
                    payload.column,
                    arrival_phase,
                ),
            ).fetchone()
        if existing is not None:
            return {"ok": True, "deduplicated": True, "incident": _incident_dict(existing)}
        cursor = db.execute(
            "INSERT INTO incidents(release_id, public_url, resource_path, resource_sha256, "
            "public_snapshot, line, column, message, arrival_phase, status, locate_result, "
            "locate_message, created_at, located_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                release_row["id"] if release_row else None,
                payload.public_url,
                normalized_path,
                resource_sha,
                json.dumps(snapshot, ensure_ascii=False),
                payload.line,
                payload.column,
                payload.message,
                arrival_phase,
                status,
                json.dumps(locate_result, ensure_ascii=False) if locate_result else None,
                locate_message,
                time.time(),
                time.time() if status == "located" else None,
            ),
        )
        incident_id = cursor.lastrowid
        row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    return {"ok": True, "deduplicated": False, "incident": _incident_dict(row)}


@router.get("/incidents")
def list_incidents() -> dict[str, Any]:
    with closing(connect()) as db:
        rows = db.execute("SELECT * FROM incidents ORDER BY id").fetchall()
    return {"items": [_incident_dict(row) for row in rows], "total": len(rows)}


@router.get("/incidents/{incident_id}")
def get_incident(incident_id: int) -> dict[str, Any]:
    with closing(connect()) as db:
        row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "故障记录不存在")
    detail = _incident_dict(row)
    # 重新打开故障记录时，附带私有归档里的资源摘要，便于与公开资产核对。
    if row["release_id"]:
        release_row = get_release(row["release_id"])
        manifest = json.loads(release_row["manifest"])
        asset = find_asset(manifest, row["resource_path"])
        if asset:
            archived_file = Path(release_row["archive_dir"]) / "public" / asset["public_path"]
            map_kept = bool(asset.get("map_path")) and (
                Path(release_row["archive_dir"]) / "private" / "maps" / asset["map_path"]
            ).is_file()
            detail["archived_asset"] = {
                "release_id": row["release_id"],
                "public_path": asset["public_path"],
                "sha256": sha256_file(archived_file) if archived_file.is_file() else None,
                "map_path": asset.get("map_path"),
                "private_map_kept": map_kept,
            }
    return detail


@router.post("/incidents/{incident_id}/retry")
def retry_incident(incident_id: int) -> dict[str, Any]:
    """私有映射补齐后恢复处理；no_match 为终态，不会被重试覆盖。"""
    with closing(connect()) as db, db:
        row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "故障记录不存在")
        if row["status"] == "located":
            return {"ok": True, "incident": _incident_dict(row)}
        if row["status"] == "no_match":
            raise HTTPException(409, "该位置在映射中确实没有匹配点，属终态，无法恢复定位")
        if row["release_id"] is None:
            raise HTTPException(409, "记录未关联到任何发布，无法定位")
        release_row = get_release(row["release_id"])
        manifest = json.loads(release_row["manifest"])
        asset = find_asset(manifest, row["resource_path"])
        if asset is None:
            raise HTTPException(409, "发布清单不含该资源，无法定位")
        status, locate_result, locate_message = private_locate(
            release_row, asset, row["line"], row["column"]
        )
        if status == "unavailable":
            # 资料仍缺失：保留原记录与当时的公开资源标识，仅返回现状。
            return {"ok": False, "incident": _incident_dict(row)}
        db.execute(
            "UPDATE incidents SET status=?, locate_result=?, locate_message=?, located_at=? "
            "WHERE id=?",
            (
                status,
                json.dumps(locate_result, ensure_ascii=False) if locate_result else None,
                locate_message,
                time.time(),
                incident_id,
            ),
        )
        row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    return {"ok": True, "incident": _incident_dict(row)}


@router.get("/releases/{release_id}/assets/{path:path}")
def archived_asset_info(release_id: str, path: str) -> dict[str, Any]:
    """核对旧会话引用的业务资源：只返回归档元数据与摘要，不回传映射内容。"""
    row = get_release(release_id)
    if row is None:
        raise HTTPException(404, "发布不存在")
    manifest = json.loads(row["manifest"])
    asset = find_asset(manifest, path)
    if asset is None:
        raise HTTPException(404, "该发布不含此资源")
    archived_file = Path(row["archive_dir"]) / "public" / asset["public_path"]
    live_file = PUBLIC_ROOT / asset["public_path"]
    return {
        "release_id": release_id,
        "public_path": asset["public_path"],
        "archived_sha256": sha256_file(archived_file) if archived_file.is_file() else None,
        "live_sha256": sha256_file(live_file) if live_file.is_file() else None,
        "served_in_current_public": live_file.is_file(),
        "private_map_kept": bool(asset.get("map_path"))
        and (Path(row["archive_dir"]) / "private" / "maps" / asset["map_path"]).is_file(),
    }
