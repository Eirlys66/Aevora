"""产物（文件与产物登记）测试。

关注点不是"能传上去"，而是**哪些必须拒绝**：
路径穿越、绝对路径、跨项目归属、超限、以及库被改后的越界下载。
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from app.api.deps import settings_dep
from app.db import connect, tx


def upload(
    client,
    project_id: str,
    *,
    name: str = "note.txt",
    content: bytes = b"hello world",
    task_id: str | None = None,
    job_id: str | None = None,
    content_type: str = "text/plain",
):
    data: dict[str, str] = {}
    if task_id is not None:
        data["task_id"] = task_id
    if job_id is not None:
        data["job_id"] = job_id
    return client.post(
        f"/api/projects/{project_id}/artifacts",
        files={"file": (name, content, content_type)},
        data=data,
    )


def _files_under(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def test_upload_saves_file_and_records_metadata(client, project, task, settings):
    content = b"# readme\nhello artifact\n"
    response = upload(
        client,
        project["id"],
        name="readme.md",
        content=content,
        task_id=task["id"],
        content_type="text/markdown",
    )
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["project_id"] == project["id"]
    assert body["task_id"] == task["id"]
    assert body["job_id"] is None
    assert body["filename"] == "readme.md"
    assert body["kind"] == "upload"
    assert body["size_bytes"] == len(content)
    assert body["sha256"] == hashlib.sha256(content).hexdigest()
    assert body["content_type"] == "text/markdown"
    assert body["download_url"] == f"/api/artifacts/{body['id']}/download"
    # 绝对路径不外发
    assert "storage_path" not in body

    # rel_path 是"项目内相对路径"：任务目录开头，不含绝对路径或 ..
    rel = Path(body["rel_path"])
    assert not rel.is_absolute()
    assert ".." not in rel.parts
    assert rel.parts[0] == task["id"]

    on_disk = settings.artifacts_dir / project["name"] / rel
    assert on_disk.is_file()
    assert on_disk.read_bytes() == content

    # 事件里也要有痕迹，时间线才能看到
    events = client.get(f"/api/events?task_id={task['id']}").json()["events"]
    created = [e for e in events if e["type"] == "artifact.created"]
    assert len(created) == 1
    assert created[0]["payload"]["artifact_id"] == body["id"]
    assert created[0]["payload"]["size_bytes"] == len(content)


def test_upload_without_task_lands_in_unassigned(client, project, task, settings):
    response = upload(client, project["id"], name="项目级说明.txt", content=b"x")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_id"] is None
    assert Path(body["rel_path"]).parts[0] == "_unassigned"
    assert (settings.artifacts_dir / project["name"] / body["rel_path"]).is_file()

    assert client.get(f"/api/tasks/{task['id']}/artifacts").json()["artifacts"] == []
    assert len(client.get(f"/api/projects/{project['id']}/artifacts").json()["artifacts"]) == 1


def test_lists_are_scoped_to_task_and_project(client, project, task):
    upload(client, project["id"], name="a.txt", task_id=task["id"])
    upload(client, project["id"], name="b.txt", task_id=task["id"])
    upload(client, project["id"], name="c.txt")

    task_items = client.get(f"/api/tasks/{task['id']}/artifacts").json()["artifacts"]
    project_items = client.get(f"/api/projects/{project['id']}/artifacts").json()["artifacts"]
    assert [i["filename"] for i in task_items] == ["b.txt", "a.txt"]
    assert len(project_items) == 3


def test_unicode_filename_roundtrip(client, project, task, settings):
    name = "周报 2026-10-22.txt"
    content = "中文内容".encode("utf-8")
    response = upload(client, project["id"], name=name, content=content, task_id=task["id"])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["filename"] == name
    assert (settings.artifacts_dir / project["name"] / body["rel_path"]).is_file()

    download = client.get(body["download_url"])
    assert download.status_code == 200
    assert download.content == content
    disposition = download.headers["content-disposition"]
    assert disposition.startswith("attachment")
    assert "utf-8" in disposition.lower()


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "sub/dir.txt",
        "a\\b.txt",
        "/etc/passwd",
        "..",
        " . ",
    ],
)
def test_dangerous_filenames_are_rejected(client, project, settings, bad_name):
    response = upload(client, project["id"], name=bad_name, content=b"x")
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "invalid_request"

    # 既没有落库，也没有在磁盘上留下任何东西
    rows = client.get(f"/api/projects/{project['id']}/artifacts").json()["artifacts"]
    assert rows == []
    assert _files_under(settings.artifacts_dir) == []
    assert not (settings.artifacts_dir.parent / "evil.txt").exists()


@pytest.mark.parametrize("bad_name", ["\x00null.txt", "line\nbreak.txt", "", "   ", "a" * 181])
def test_filename_whitelist_rejects_control_and_overlong(bad_name):
    """控制字符与超长名在 HTTP 头里不好构造，直接测白名单函数。"""
    from app.security import PathSecurityError, sanitize_filename

    with pytest.raises(PathSecurityError):
        sanitize_filename(bad_name)


def test_oversize_upload_is_rejected_and_leaves_nothing(client, project, settings):
    tiny = replace(settings, max_upload_bytes=16)
    client.app.dependency_overrides[settings_dep] = lambda: tiny
    try:
        response = upload(client, project["id"], name="big.bin", content=b"x" * 4096)
    finally:
        client.app.dependency_overrides.clear()

    assert response.status_code == 413, response.text
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["detail"]["max_bytes"] == 16

    assert client.get(f"/api/projects/{project['id']}/artifacts").json()["artifacts"] == []
    # 临时 .part 文件也要清掉，不能因为一次失败的上传留下垃圾
    assert _files_under(settings.artifacts_dir) == []


def test_download_is_attachment_not_inline(client, project, task):
    content = b"<html><script>alert(1)</script></html>"
    body = upload(
        client,
        project["id"],
        name="evil.html",
        content=content,
        task_id=task["id"],
        content_type="text/html",
    ).json()

    response = client.get(body["download_url"])
    assert response.status_code == 200
    assert response.content == content
    # 即便上传的是 HTML，也强制按二进制附件下载，不在同源里渲染
    assert response.headers["content-type"].startswith("application/octet-stream")
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"


def test_download_rejects_tampered_storage_path(client, project, settings):
    body = upload(client, project["id"], name="ok.txt", content=b"ok").json()

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE artifacts SET storage_path = ? WHERE id = ?",
                ("/etc/passwd", body["id"]),
            )
    finally:
        conn.close()

    response = client.get(body["download_url"])
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"


def test_download_reports_missing_file(client, project, settings):
    body = upload(client, project["id"], name="gone.txt", content=b"bye").json()
    (settings.artifacts_dir / project["name"] / body["rel_path"]).unlink()

    response = client.get(body["download_url"])
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_unknown_artifact_is_404(client):
    assert client.get("/api/artifacts/art_missing").status_code == 404
    assert client.get("/api/artifacts/art_missing/download").status_code == 404


def test_task_must_belong_to_project(client, project, task):
    other = client.post("/api/projects", json={"name": "other", "goal": ""}).json()
    response = upload(client, other["id"], task_id=task["id"])
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "invalid_request"


def test_job_link_requires_same_task(client, task, low_risk_proposal):
    job = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()["job"]

    ok = upload(client, task["project_id"], task_id=task["id"], job_id=job["id"])
    assert ok.status_code == 201, ok.text
    assert ok.json()["job_id"] == job["id"]

    # 只给作业不给任务：无法判断归属，直接拒绝
    no_task = upload(client, task["project_id"], job_id=job["id"])
    assert no_task.status_code == 422

    missing = upload(client, task["project_id"], task_id=task["id"], job_id="job_missing")
    assert missing.status_code == 404


def test_archived_project_rejects_upload(client, project):
    client.patch(f"/api/projects/{project['id']}", json={"status": "archived"})
    response = upload(client, project["id"], name="late.txt", content=b"x")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
