"""私有故障定位端到端验收测试。

覆盖需求：
* 用信息源管理模块的真实调用点验证：压缩脚本位置可经私有映射回到该版
  源码文件与行，并能区分同一版本的不同资源；
* 前后两版同一调用点落在不同源码行，先发新版再回滚；
* 保留一条新版产生、回滚后才到达的诊断记录；
* 公开发布目录与实际静态响应中独立/内联映射均为零；
* 资料缺失（unavailable，可恢复）与确实没有匹配点（no_match，终态）分别处理；
* 验收覆盖“脚本无映射注释、目录留有映射文件”；
* 旧会话可回查引用资源；回滚不会让新版异常落到旧版同名文件上。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer

import pytest

from app import source_locate, sourcemap

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
PACK_SCRIPT = FRONTEND / "scripts" / "pack-release.mjs"
PUBLIC_ROOT = Path(os.environ["SOURCE_LOCATE_PUBLIC"])
ARCHIVE_ROOT = Path(os.environ["SOURCE_LOCATE_ARCHIVE"])
API = "/api/source-locate"
WORKBENCH = "assets/source-workbench.js"
VENDOR = "assets/vendor-entry.js"
MARKERS = {WORKBENCH: "SOURCE_MODULE_CALLSITE", VENDOR: "SOURCE_VENDOR_ENTRY"}


def pack_release(version: str, banner_lines: int, out: Path, orphan: bool = False) -> Path:
    cmd = [
        "node",
        str(PACK_SCRIPT),
        "--version",
        version,
        "--banner-lines",
        str(banner_lines),
        "--out",
        str(out),
    ]
    if orphan:
        cmd.append("--with-orphan-map")
    result = subprocess.run(
        cmd, cwd=FRONTEND, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    return out


def release_id(version: str) -> str:
    return f"rel-{version.replace('.', '-')}"


def marker_column(public_root: Path, resource: str, marker: str) -> int:
    text = (public_root / resource).read_text(encoding="utf-8")
    return text.splitlines()[0].index(marker)


def start_static_server(root: Path):
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    server = ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    return base_url, server


@pytest.fixture(scope="module")
def live_server():
    base_url, server = start_static_server(PUBLIC_ROOT)
    yield base_url
    server.shutdown()
    server.server_close()


class TestSourceMapDecoder:
    def test_vlq_decode_and_locate(self):
        # AAAA -> 生成列0、源0、源码行0、源码列0；对外行号转 1-based。
        data = {"sources": ["a.js"], "mappings": "AAAA"}
        assert sourcemap.locate(data, 1, 0) == {
            "source_file": "a.js",
            "source_line": 1,
            "source_column": 0,
        }

    def test_generated_only_segment_has_no_match(self):
        # 单独的 "A" 段只有生成列、没有源码信息。
        data = {"sources": ["a.js"], "mappings": "A"}
        assert sourcemap.locate(data, 1, 0) is None

    def test_line_beyond_generated_output_is_no_match(self):
        data = {"sources": ["a.js"], "mappings": "AAAA"}
        assert sourcemap.locate(data, 99, 0) is None

    def test_signed_vlq_values(self):
        # VLQ 把数值存为 2n（负数置最低位）：E=4 -> +2，D=3 -> -1。
        assert sourcemap.decode_vlq("EAAA") == [2, 0, 0, 0]
        assert sourcemap.decode_vlq("DAAA") == [-1, 0, 0, 0]


class TestPackagedReleases:
    def test_two_versions_same_callsite_different_lines(self, tmp_path):
        v1_dir = pack_release("2026.12.08-v1", 1, tmp_path / "v1")
        v2_dir = pack_release("2026.12.08-v2", 4, tmp_path / "v2")

        for staging in (v1_dir, v2_dir):
            for resource in (WORKBENCH, VENDOR):
                code = (staging / "public" / resource).read_text(encoding="utf-8")
                # 公开脚本既无外部映射注释，也无内联映射。
                assert "sourceMappingURL=" not in code
                assert "sourceMappingURL=data:" not in code
                assert not list((staging / "public").rglob("*.map"))
                private_map = staging / "private" / "maps" / (Path(resource).name + ".map")
                map_data = json.loads(private_map.read_text(encoding="utf-8"))
                assert map_data["sourcesContent"], "私有映射必须内含原始源码"

        v1_column = marker_column(v1_dir / "public", WORKBENCH, MARKERS[WORKBENCH])
        v2_column = marker_column(v2_dir / "public", WORKBENCH, MARKERS[WORKBENCH])
        v1_line = sourcemap.locate_in_file(
            v1_dir / "private/maps/source-workbench.js.map", 1, v1_column
        )["source_line"]
        v2_line = sourcemap.locate_in_file(
            v2_dir / "private/maps/source-workbench.js.map", 1, v2_column
        )["source_line"]
        assert v2_line == v1_line + 3  # 同一调用点，版头差 3 行


class TestPrivateLocateScenario:
    def test_full_publish_rollback_lifecycle(self, client, tmp_path, live_server):
        v1 = "2026.12.08-v1"
        v2 = "2026.12.08-v2"
        v1_dir = pack_release(v1, 1, tmp_path / "v1")
        v2_dir = pack_release(v2, 4, tmp_path / "v2")

        # ---- 发布 v1 ----
        resp = client.post(f"{API}/releases", json={"staging_dir": str(v1_dir)})
        assert resp.status_code == 200
        assert resp.json()["release_id"] == release_id(v1)

        acceptance = client.get(f"{API}/releases/{release_id(v1)}/acceptance").json()
        assert acceptance["checks"]["passed"] is True
        assert acceptance["checks"]["scripts_without_map_comment"] is True

        inventory = client.get(f"{API}/public-inventory").json()
        assert inventory["publicly_available_map_count"] == 0
        assert inventory["map_files"] == []
        assert inventory["inline_maps"] == []

        # ---- 实际静态响应：独立与内联映射均为零 ----
        live = client.get(
            f"{API}/public-inventory", params={"base_url": live_server}
        ).json()
        assert live["live_map_served_count"] == 0
        assert live["live_inline_map_count"] == 0
        for item in live["live_http"]:
            assert item["has_inline_map"] is False
            assert item["map_served"] is False
            assert item["map_status"] == 404
            disk_item = next(
                r for r in live["resources"] if r["path"] == item["path"]
            )
            assert item["sha256"] == disk_item["sha256"]

        v1_sha = next(
            r["sha256"] for r in live["resources"] if r["path"] == WORKBENCH
        )

        # ---- v1 信息源工作台异常 -> 定位到该版源码文件与行 ----
        col = marker_column(PUBLIC_ROOT, WORKBENCH, MARKERS[WORKBENCH])
        resp = client.post(
            f"{API}/incidents",
            json={
                "public_url": f"{live_server}/{WORKBENCH}",
                "resource_path": WORKBENCH,
                "line": 1,
                "column": col,
                "message": "信息源页面前端异常",
            },
        )
        assert resp.status_code == 200
        incident_v1 = resp.json()["incident"]
        assert incident_v1["status"] == "located"
        assert incident_v1["locate_result"]["source_file"] == "source-workbench.js"
        assert incident_v1["locate_result"]["source_line"] == 6
        assert incident_v1["release_id"] == release_id(v1)
        # 定位结果已回写故障清单，并保留提交当时的公开资源标识。
        assert incident_v1["resource_sha256"] == v1_sha
        listing = client.get(f"{API}/incidents").json()
        assert listing["total"] == 1
        assert listing["items"][0]["locate_result"]["source_line"] == 6

        # ---- 同版本不同资源：vendor 入口定位到另一个源码文件 ----
        vendor_col = marker_column(PUBLIC_ROOT, VENDOR, MARKERS[VENDOR])
        resp = client.post(
            f"{API}/incidents",
            json={
                "public_url": f"{live_server}/{VENDOR}",
                "resource_path": VENDOR,
                "line": 1,
                "column": vendor_col,
            },
        )
        vendor_incident = resp.json()["incident"]
        assert vendor_incident["status"] == "located"
        assert vendor_incident["locate_result"]["source_file"] == "vendor-entry.js"
        assert vendor_incident["locate_result"]["source_line"] == 6
        assert (
            vendor_incident["locate_result"]["source_file"]
            != incident_v1["locate_result"]["source_file"]
        )

        # ---- 发布 v2：同一调用点，源码行号不同 ----
        resp = client.post(f"{API}/releases", json={"staging_dir": str(v2_dir)})
        assert resp.status_code == 200
        releases = client.get(f"{API}/releases").json()["items"]
        statuses = {r["release_id"]: r["status"] for r in releases}
        assert statuses[release_id(v1)] == "superseded"
        assert statuses[release_id(v2)] == "published"

        v2_col = marker_column(PUBLIC_ROOT, WORKBENCH, MARKERS[WORKBENCH])
        resp = client.post(
            f"{API}/incidents",
            json={
                "public_url": f"{live_server}/{WORKBENCH}",
                "resource_path": WORKBENCH,
                "line": 1,
                "column": v2_col,
            },
        )
        incident_v2_live = resp.json()["incident"]
        assert incident_v2_live["release_id"] == release_id(v2)
        assert incident_v2_live["arrival_phase"] == "before_rollback"
        assert incident_v2_live["locate_result"]["source_line"] == 9
        assert incident_v2_live["locate_result"]["source_file"] == "source-workbench.js"
        v2_sha = incident_v2_live["resource_sha256"]
        assert v2_sha != v1_sha

        # ---- 回滚到 v1 ----
        resp = client.post(f"{API}/releases/{release_id(v2)}/rollback")
        assert resp.status_code == 200
        assert resp.json()["active_release"] == release_id(v1)
        current_inventory = client.get(f"{API}/public-inventory").json()
        current_sha = next(
            r["sha256"]
            for r in current_inventory["resources"]
            if r["path"] == WORKBENCH
        )
        assert current_sha == v1_sha  # 公开目录恢复为 v1 内容

        # ---- 回滚后才到达的 v2 诊断：保留一条新版产生、回滚后到达的记录 ----
        # 浏览器出错时新版仍在线，但上报在回滚后才到达；其公开快照捕获到的
        # 是回滚后的 v1 资源标识，私有定位仍按 v2 映射解析。
        late_payload = {
            "public_url": f"{live_server}/{WORKBENCH}",
            "resource_path": WORKBENCH,
            "line": 1,
            "column": v2_col,
            "release_id": release_id(v2),
            "message": "新版异常在回滚后才到达",
        }
        resp = client.post(f"{API}/incidents", json=late_payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["deduplicated"] is False
        late = body["incident"]
        assert late["status"] == "located"
        assert late["arrival_phase"] == "after_rollback"
        assert late["release_id"] == release_id(v2)
        assert late["locate_result"]["source_line"] == 9
        # 记录保留提交当时（回滚后）公开站点的资源标识：即 v1 的摘要。
        assert late["resource_sha256"] == v1_sha

        # 同一异常回滚后重复提交：只保留一份该版本的定位结果。
        resp = client.post(f"{API}/incidents", json=late_payload)
        assert resp.json()["deduplicated"] is True
        all_incidents = client.get(f"{API}/incidents").json()["items"]
        v2_records = [
            item
            for item in all_incidents
            if item["release_id"] == release_id(v2)
            and item["resource_path"] == WORKBENCH
            and item["line"] == 1
            and item["column"] == v2_col
        ]
        # 在线记录与回滚后到达的记录各一份；回滚后的重复提交不再新增。
        assert len(v2_records) == 2
        late_only = [item for item in v2_records if item["id"] == late["id"]]
        assert len(late_only) == 1
        assert late_only[0]["resource_sha256"] == v1_sha

        # 回滚不会让新版异常悄悄落到旧版同名文件：
        # v2 记录行号 9，v1 同名资源记录行号 6，各自保留。
        v1_records = [
            item
            for item in all_incidents
            if item["release_id"] == release_id(v1)
            and item["resource_path"] == WORKBENCH
        ]
        assert v1_records[0]["locate_result"]["source_line"] == 6
        assert v2_records[0]["locate_result"]["source_line"] == 9

        # 不带 release_id 的新异常归属当前已发布的 v1。
        resp = client.post(
            f"{API}/incidents",
            json={
                "public_url": f"{live_server}/{WORKBENCH}",
                "resource_path": WORKBENCH,
                "line": 1,
                "column": 4,
            },
        )
        assert resp.json()["incident"]["release_id"] == release_id(v1)

        # ---- 重新打开故障记录：公开资产摘要 + 私有源码行号 ----
        detail = client.get(f"{API}/incidents/{late['id']}").json()
        assert detail["locate_result"]["source_line"] == 9
        assert detail["archived_asset"]["sha256"] == v2_sha
        assert detail["archived_asset"]["private_map_kept"] is True

        # ---- 旧会话回查它引用的业务资源 ----
        asset = client.get(
            f"{API}/releases/{release_id(v2)}/assets/{WORKBENCH}"
        ).json()
        assert asset["archived_sha256"] == v2_sha
        assert asset["live_sha256"] == v1_sha
        # 同名路径仍在公开目录，但当前内容是 v1；旧会话凭归档摘要可区分，
        # 回滚不会让新版异常悄悄落到旧版同名文件上。
        assert asset["served_in_current_public"] is True
        assert asset["archived_sha256"] != asset["live_sha256"]
        assert asset["private_map_kept"] is True

    def test_unavailable_then_retry_recovers(self, client, tmp_path, live_server):
        version = "2026.12.08-r1"
        staging = pack_release(version, 2, tmp_path / "r1")
        client.post(f"{API}/releases", json={"staging_dir": str(staging)})
        rid = release_id(version)
        map_file = ARCHIVE_ROOT / rid / "private" / "maps" / "source-workbench.js.map"
        hidden = map_file.with_suffix(".map.hidden")
        shutil.move(map_file, hidden)
        try:
            resp = client.post(
                f"{API}/incidents",
                json={
                    "public_url": f"{live_server}/{WORKBENCH}",
                    "resource_path": WORKBENCH,
                    "line": 1,
                    "column": 2,
                },
            )
            incident = resp.json()["incident"]
            assert incident["status"] == "unavailable"
            snapshot_sha = incident["resource_sha256"]
            assert snapshot_sha  # 资料缺失时仍保留公开资源标识
            retry = client.post(f"{API}/incidents/{incident['id']}/retry")
            assert retry.json()["ok"] is False
            assert retry.json()["incident"]["status"] == "unavailable"
        finally:
            shutil.move(hidden, map_file)

        retry = client.post(f"{API}/incidents/{incident['id']}/retry")
        assert retry.status_code == 200
        recovered = retry.json()["incident"]
        assert recovered["status"] == "located"
        assert recovered["locate_result"]["source_file"] == "source-workbench.js"
        # 恢复处理不覆盖提交当时保存的公开资源标识。
        assert recovered["resource_sha256"] == snapshot_sha
        assert recovered["public_snapshot"]["resources"]

    def test_no_match_is_terminal(self, client, tmp_path, live_server):
        version = "2026.12.08-r2"
        staging = pack_release(version, 1, tmp_path / "r2")
        client.post(f"{API}/releases", json={"staging_dir": str(staging)})
        resp = client.post(
            f"{API}/incidents",
            json={
                "public_url": f"{live_server}/{WORKBENCH}",
                "resource_path": WORKBENCH,
                "line": 99,  # 压缩脚本只有一行，确实没有匹配点
                "column": 0,
            },
        )
        incident = resp.json()["incident"]
        assert incident["status"] == "no_match"
        assert incident["locate_result"] is None
        retry = client.post(f"{API}/incidents/{incident['id']}/retry")
        assert retry.status_code == 409  # 终态不可恢复


class TestOrphanMapAcceptance:
    def test_orphan_detection_distinguishes_referenced_maps(self, tmp_path):
        from app.source_locate import public_inventory

        root = tmp_path / "pub"
        (root / "assets").mkdir(parents=True)
        (root / "assets" / "a.js").write_text(
            "var x=1\n//# sourceMappingURL=a.js.map\n", encoding="utf-8"
        )
        (root / "assets" / "a.js.map").write_text(
            '{"sources":[],"mappings":""}', encoding="utf-8"
        )
        (root / "assets" / "orphan.js.map").write_text(
            '{"sources":[],"mappings":""}', encoding="utf-8"
        )
        inventory = public_inventory(root)
        # 被引用的映射不算孤立，无注释对应的 orphan 才是孤立映射。
        assert inventory["orphan_map_files"] == ["assets/orphan.js.map"]
        assert inventory["map_files"] == [
            "assets/a.js.map",
            "assets/orphan.js.map",
        ]

    def test_orphan_map_fails_acceptance_while_script_has_no_comment(
        self, client, tmp_path
    ):
        version = "2026.12.08-orphan"
        staging = pack_release(version, 1, tmp_path / "orphan", orphan=True)
        client.post(f"{API}/releases", json={"staging_dir": str(staging)})
        rid = release_id(version)

        # 脚本本身依然没有映射注释。
        script = (PUBLIC_ROOT / WORKBENCH).read_text(encoding="utf-8")
        assert "sourceMappingURL=" not in script

        inventory = client.get(f"{API}/public-inventory").json()
        assert inventory["map_files"]  # 目录里却留有映射文件
        acceptance = client.get(f"{API}/releases/{rid}/acceptance").json()
        assert acceptance["checks"]["scripts_without_map_comment"] is True
        assert acceptance["checks"]["no_orphan_map_files"] is False
        assert acceptance["checks"]["passed"] is False

    def test_clean_release_passes_acceptance(self, client, tmp_path):
        version = "2026.12.08-clean"
        staging = pack_release(version, 1, tmp_path / "clean")
        client.post(f"{API}/releases", json={"staging_dir": str(staging)})
        acceptance = client.get(
            f"{API}/releases/{release_id(version)}/acceptance"
        ).json()
        assert acceptance["checks"]["passed"] is True
        assert acceptance["private_maps"]  # 私有映射仍在归档中
