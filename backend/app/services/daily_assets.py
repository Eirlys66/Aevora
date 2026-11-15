"""日常区附件资源：上传、存储、元数据、相册。

与工作区产物（artifacts）的关系：只复用其安全工具（``security.py`` 的
路径校验与文件名净化、``max_upload_bytes`` 上限），不复用其归属模型——
日常资源的归属是人格/会话，不是项目/任务，存放在独立的
``data/daily/media/`` 目录，两条链路互不混写。

方案依据（项目外《Aevora-上下文组合实施方案》v2 §4.1 / §5 / §10）：

* 客户端与模型只见 ``asset_id``；服务器内相对路径不外泄。
* ``status`` 是物理就绪状态；是否已被消息引用（staging 语义）由
  ``daily_message_assets`` 判定，两者不混为一谈。
* 同会话同内容（sha256）只保留一份资源；跨会话不去重。
* 图片格式以实际字节判断（magic bytes），不信扩展名与声明 MIME。
"""

from __future__ import annotations

from . import memory_prompts

import base64
import hashlib
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..security import PathSecurityError, resolve_within
from ..clock import utcnow_iso
from ..ids import new_id

# 官方视觉接口支持的格式（以字节判断，不信声明）。
IMAGE_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
)
RIFF_SENTINEL = b"RIFF"
WEBP_SENTINEL = b"WEBP"

MAX_FILENAME_BYTES = 180
# 一条消息允许携带的附件上限（图片+文件合计；方案 §5「数量上限」）。
MAX_TURN_ASSETS = 10
DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 100

_CHUNK_BYTES = 256 * 1024


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sniff_image(head: bytes) -> tuple[str, str] | None:
    """从文件头判断图片格式；返回 (mime, 扩展名) 或 None。"""
    for signature, mime, ext in IMAGE_SIGNATURES:
        if head.startswith(signature):
            return mime, ext
    if head[:4] == RIFF_SENTINEL and head[8:12] == WEBP_SENTINEL:
        return "image/webp", ".webp"
    return None


def _safe_extension(filename: str | None, declared: str | None) -> str:
    """文件的保守扩展名：只接受字母数字后缀，不接受任何路径片段。"""
    raw = (filename or "").rsplit(".", 1)
    if len(raw) == 2 and raw[1].isalnum() and len(raw[1]) <= 12:
        return "." + raw[1].lower()
    mapping = {
        "text/plain": ".txt", "text/markdown": ".md", "application/json": ".json",
        "text/csv": ".csv", "application/pdf": ".pdf",
    }
    return mapping.get((declared or "").split(";")[0].strip().lower(), ".bin")


def _load_conversation(conn: sqlite3.Connection, conversation_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM daily_conversations WHERE id=? AND archived_at IS NULL",
        (conversation_id,),
    ).fetchone()
    if row is None:
        raise NotFound("会话不存在或已归档")
    return row


def upload_asset(
    settings: Settings, persona_id: str, conversation_id: str, *,
    stream: BinaryIO, filename: str | None, content_type: str | None,
    kind: str, declared_size: int | None = None,
) -> dict[str, Any]:
    """上传一个附件原件并登记资源；返回资源元数据。

    ``declared_size`` 只用于提前拒绝；真正上限在写盘循环里按实际字节数判定。
    同会话同 sha256 返回既有资源（幂等上传），刚写盘的重复文件被清理。
    """
    if kind not in {"image", "file"}:
        raise InvalidRequest("kind 只能是 image 或 file")
    max_bytes = settings.max_upload_bytes

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conversation = _load_conversation(conn, conversation_id)
            if conversation["persona_id"] != persona_id:
                raise InvalidRequest("会话不属于该人格")
    finally:
        conn.close()

    if declared_size is not None and declared_size > max_bytes:
        raise InvalidRequest(
            f"文件超过上传上限：{declared_size} 字节 > {max_bytes} 字节"
        )

    now = _utcnow()
    asset_id = new_id("asset")
    rel_dir = f"{kind}s/{now:%Y/%m/%d}"

    tmp_path: Path | None = None
    target: Path | None = None
    digest = hashlib.sha256()
    size = 0
    head = b""
    try:
        base_dir = resolve_within(settings.daily_media_dir, settings.daily_media_dir / rel_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = base_dir / f".{asset_id}.part"
        with open(tmp_path, "wb") as handle:
            while True:
                chunk = stream.read(_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise InvalidRequest(
                        f"文件超过上传上限：已写入 {size} 字节，上限 {max_bytes} 字节"
                    )
                if not head:
                    head = chunk[:64]
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if size == 0:
            raise InvalidRequest("上传内容为空")

        mime: str
        ext: str
        if kind == "image":
            sniffed = sniff_image(head)
            if sniffed is None:
                raise InvalidRequest(
                    "不支持的图片格式；只接受 JPEG、PNG、GIF、WebP（以文件内容判断）"
                )
            mime, ext = sniffed
        else:
            mime = (content_type or "application/octet-stream").split(";")[0].strip() or "application/octet-stream"
            ext = _safe_extension(filename, mime)

        target = resolve_within(settings.daily_media_dir, base_dir / f"{asset_id}{ext}")
        os.replace(tmp_path, target)
        tmp_path = None
        relpath = str(target.relative_to(settings.daily_media_dir))
    except PathSecurityError as exc:
        raise InvalidRequest(f"存储路径越界：{exc}") from exc
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    # 图片待视觉描述；文件批一段不做预提取（读取工具按需读原件）。
    extraction_status = "pending" if kind == "image" else "not_required"

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_assets WHERE conversation_id=? AND sha256=?",
                (conversation_id, digest.hexdigest()),
            ).fetchone()
            if existing is not None:
                # 幂等上传：返回既有资源，清理本次落盘的重复文件。
                if target is not None:
                    target.unlink(missing_ok=True)
                return _serialize(existing)
            conn.execute(
                "INSERT INTO daily_assets (id, persona_id, conversation_id, kind, origin, "
                "original_filename, mime_type, size_bytes, sha256, storage_relpath, "
                "width, height, status, extraction_status, extracted_relpath, "
                "extraction_version, extraction_error_code, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)",
                (
                    asset_id, persona_id, conversation_id, kind, "user_upload",
                    (filename or None), mime, size, digest.hexdigest(), relpath,
                    None, None, "ready", extraction_status, utcnow_iso(),
                ),
            )
            row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
    except BaseException:
        # 落库失败：删掉刚写的文件，不留孤儿。
        if target is not None:
            target.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return _serialize(row)


def get_asset(settings: Settings, persona_id: str, asset_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["persona_id"] != persona_id:
        raise NotFound("资源不存在")
    return _serialize(row)


def resolve_content(
    settings: Settings, persona_id: str, asset_id: str,
) -> tuple[dict[str, Any], Path]:
    """返回资源元数据与原件绝对路径；路径保证落在媒体根目录内。

    注意存储相对路径从原始行取（``_serialize`` 会删掉它，不外泄给调用方），
    只在本函数内用于定位文件。
    """
    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["persona_id"] != persona_id:
        raise NotFound("资源不存在")
    if row["status"] not in {"ready"}:
        raise Conflict(f"资源当前不可用（status={row['status']}）")
    try:
        path = resolve_within(
            settings.daily_media_dir, settings.daily_media_dir / str(row["storage_relpath"]))
    except PathSecurityError as exc:
        raise InvalidRequest(f"资源路径越界：{exc}") from exc
    if not path.is_file():
        raise Conflict("资源原件缺失")
    return _serialize(row), path


def is_bound(settings: Settings, asset_id: str) -> bool:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM daily_message_assets WHERE asset_id=? LIMIT 1", (asset_id,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def list_album(
    settings: Settings, persona_id: str, *,
    conversation_id: str | None = None, origin: str | None = None,
    page: int = 1, page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """日常区图片相册：只列 kind=image 且已被消息引用的资源。

    未发送暂存（上传了还没随消息发出）不进相册——"引用"即"已进入聊天记录"。
    """
    if origin is not None and origin not in {"user_upload", "model_generated"}:
        raise InvalidRequest("origin 筛选只能是 user_upload 或 model_generated")
    page = max(1, page)
    page_size = min(max(1, page_size), MAX_PAGE_SIZE)

    clauses = ["a.persona_id=?", "a.kind='image'", "a.status='ready'"]
    params: list[Any] = [persona_id]
    if conversation_id is not None:
        clauses.append("a.conversation_id=?")
        params.append(conversation_id)
    if origin is not None:
        clauses.append("a.origin=?")
        params.append(origin)
    where = " AND ".join(clauses)

    conn = connect(settings.db_path)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) FROM daily_assets a WHERE {where} "
            "AND EXISTS (SELECT 1 FROM daily_message_assets m WHERE m.asset_id=a.id)",
            params,
        ).fetchone()[0]
        # 来源定位（方案 §10「回到来源消息」）：取该资源最早一次绑定，
        # 带出回合与消息 id；同资源只绑一条消息（同会话同内容幂等）。
        rows = conn.execute(
            f"SELECT a.*, "
            " (SELECT m.turn_id FROM daily_message_assets m WHERE m.asset_id=a.id "
            "  ORDER BY m.created_at, m.id LIMIT 1) AS turn_id, "
            " (SELECT m.source_message_id FROM daily_message_assets m WHERE m.asset_id=a.id "
            "  ORDER BY m.created_at, m.id LIMIT 1) AS source_message_id, "
            " (SELECT m.assistant_message_id FROM daily_message_assets m WHERE m.asset_id=a.id "
            "  ORDER BY m.created_at, m.id LIMIT 1) AS assistant_message_id "
            f"FROM daily_assets a WHERE {where} "
            "AND EXISTS (SELECT 1 FROM daily_message_assets m WHERE m.asset_id=a.id) "
            "ORDER BY a.created_at DESC, a.id DESC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    finally:
        conn.close()
    return {
        "items": [_serialize(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def bind_message_assets(
    conn: sqlite3.Connection, *, turn_id: str, source_message_id: str | None,
    assistant_message_id: str | None, asset_ids: list[str],
    purpose: str, persona_id: str, conversation_id: str,
) -> None:
    """把资源绑定到消息。在同一写事务中调用；逐项校验归属与会话。

    校验在服务层做全（ready、同人格、同会话），外键只兜底存在性。
    """
    if not asset_ids:
        return
    if (source_message_id is None) == (assistant_message_id is None):
        raise InvalidRequest("附件绑定必须且只能指向一种消息")
    seen: set[str] = set()
    for ordinal, asset_id in enumerate(asset_ids):
        if asset_id in seen:
            raise InvalidRequest(f"附件重复：{asset_id}")
        seen.add(asset_id)
        row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
        if row is None or row["persona_id"] != persona_id:
            raise InvalidRequest(f"附件不存在或不属于该人格：{asset_id}")
        if row["conversation_id"] != conversation_id:
            raise InvalidRequest(f"附件属于其他会话，不能跨会话绑定：{asset_id}")
        if row["status"] != "ready":
            raise InvalidRequest(f"附件尚未就绪：{asset_id}")
        conn.execute(
            "INSERT INTO daily_message_assets (id, turn_id, source_message_id, "
            "assistant_message_id, asset_id, ordinal, purpose, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                new_id("masset"), turn_id, source_message_id, assistant_message_id,
                asset_id, ordinal, purpose, utcnow_iso(),
            ),
        )


def assets_for_turn(conn: sqlite3.Connection, turn_id: str) -> list[dict[str, Any]]:
    """按序取一轮的附件关联（含资源元数据），历史重建用。"""
    rows = conn.execute(
        "SELECT m.*, a.kind, a.origin, a.mime_type, a.sha256, a.storage_relpath, "
        "a.status, a.original_filename, a.size_bytes, a.extraction_status, a.extracted_relpath "
        "FROM daily_message_assets m JOIN daily_assets a ON a.id=m.asset_id "
        "WHERE m.turn_id=? ORDER BY m.ordinal",
        (turn_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def assets_for_turns(
    conn: sqlite3.Connection, turn_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """一次查询多回合附件，按 ``turn_id`` 分组保序；历史重建批量取用。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    ids = list(dict.fromkeys(turn_ids))
    if not ids:
        return grouped
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT m.*, a.kind, a.origin, a.mime_type, a.sha256, a.storage_relpath, "
        "a.status, a.original_filename, a.size_bytes, a.extraction_status, a.extracted_relpath "
        f"FROM daily_message_assets m JOIN daily_assets a ON a.id=m.asset_id "
        f"WHERE m.turn_id IN ({placeholders}) ORDER BY m.turn_id, m.ordinal",
        ids,
    ).fetchall()
    for row in rows:
        grouped.setdefault(str(row["turn_id"]), []).append(dict(row))
    return grouped


def _serialize(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data.pop("storage_relpath", None)  # 相对路径不外泄
    return data


# ---------------------------------------------------------------------------
# 批次四：媒体块直传、生成图登记、视觉描述提取（方案 §8.1 / §9 / §11.3）。
# ---------------------------------------------------------------------------


def resolve_media_path(settings: Settings, asset: dict[str, Any]) -> Path:
    """由资源行解析原件绝对路径；缺失或越界明确报错，不静默降级。"""
    try:
        path = resolve_within(
            settings.daily_media_dir,
            settings.daily_media_dir / str(asset["storage_relpath"]),
        )
    except PathSecurityError as exc:
        raise InvalidRequest(f"资源路径越界（asset={asset['id']}）：{exc}") from exc
    if not path.is_file():
        raise Conflict(f"资源原件缺失（asset={asset['id']}）；图片加载失败不静默改成路径文本")
    return path


def load_image_data_uri(settings: Settings, asset: dict[str, Any]) -> str:
    """读取图片原件并编码为 ``data:`` URI；只接受图片资源。

    调用方（块数组组装、描述提取）拿到的是可直接放进 ``image_url`` 块的
    字符串；base64 只在请求构造时存在于内存，不落库、不写日志（方案 §8.1）。
    """
    if asset.get("kind") != "image":
        raise InvalidRequest(f"资源 {asset['id']} 不是图片，不能作为媒体块直传")
    if asset.get("status") != "ready":
        raise Conflict(f"资源 {asset['id']} 当前不可用（status={asset['status']}）")
    path = resolve_media_path(settings, asset)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Conflict(f"读取图片原件失败（asset={asset['id']}）：{exc}") from exc
    return "data:" + str(asset["mime_type"]) + ";base64," + base64.b64encode(raw).decode("ascii")


def image_block(
    settings: Settings, asset: dict[str, Any], *, detail: str | None = None,
) -> dict[str, Any]:
    """构造一个 OpenAI 兼容的 ``image_url`` 内容块。

    ``detail``：历史回合重发传 ``"low"``（512×512 压缩口径，方案拍板记录）；
    当前消息不传，由模型服务默认处理。
    """
    url = load_image_data_uri(settings, asset)
    image_url: dict[str, Any] = {"url": url}
    if detail is not None:
        image_url["detail"] = detail
    return {"type": "image_url", "image_url": image_url}


def register_generated_asset(
    settings: Settings, persona_id: str, conversation_id: str, *,
    data: bytes, mime_type: str | None = None,
) -> dict[str, Any]:
    """模型生成图片统一登记入口（方案 §10）。

    校验真实字节 → 落盘 → 登记 ``origin='model_generated'`` 资源。绑定由调用
    方处理：先关联生成 attempt（``daily_message_assets.assistant_message_id``
    置空），最终回答落库时再绑助手消息；生成成功但回答失败的资源保留为生成
    记录，不伪造最终助手消息。
    """
    if not data:
        raise InvalidRequest("生成图片内容为空")
    sniffed = sniff_image(data[:64])
    if sniffed is None:
        raise InvalidRequest("生成结果不是受支持的图片格式（JPEG/PNG/GIF/WebP）")
    mime, ext = sniffed
    if mime_type and mime_type.split(";")[0].strip() not in {"", mime}:
        raise InvalidRequest(f"声明类型与实际字节不符：声明 {mime_type}，实际 {mime}")
    if len(data) > settings.max_upload_bytes:
        raise InvalidRequest(
            f"生成图片超过上限：{len(data)} 字节 > {settings.max_upload_bytes} 字节"
        )

    now = _utcnow()
    asset_id = new_id("asset")
    rel_dir = f"images/{now:%Y/%m/%d}"
    base_dir = resolve_within(settings.daily_media_dir, settings.daily_media_dir / rel_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    target = resolve_within(settings.daily_media_dir, base_dir / f"{asset_id}{ext}")
    target.write_bytes(data)
    relpath = str(target.relative_to(settings.daily_media_dir))
    digest = hashlib.sha256(data).hexdigest()

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conversation = _load_conversation(conn, conversation_id)
            if conversation["persona_id"] != persona_id:
                raise InvalidRequest("会话不属于该人格")
            existing = conn.execute(
                "SELECT * FROM daily_assets WHERE conversation_id=? AND sha256=?",
                (conversation_id, digest),
            ).fetchone()
            if existing is not None:
                target.unlink(missing_ok=True)  # 同会话同内容幂等
                return _serialize(existing)
            conn.execute(
                "INSERT INTO daily_assets (id, persona_id, conversation_id, kind, origin, "
                "original_filename, mime_type, size_bytes, sha256, storage_relpath, "
                "width, height, status, extraction_status, extracted_relpath, "
                "extraction_version, extraction_error_code, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)",
                (
                    asset_id, persona_id, conversation_id, "image", "model_generated",
                    None, mime, len(data), digest, relpath,
                    None, None, "ready", "pending", utcnow_iso(),
                ),
            )
            row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return _serialize(row)


#: 描述提取的版本号；提示词或口径变化时递增，旧描述按旧版本解释。
DESCRIPTION_EXTRACTION_VERSION = "v1"

#: 描述文本长度上限。描述是给蒸馏与召回用的摘要，不是复述全部细节。
MAX_DESCRIPTION_CHARS = 600

_DESCRIPTION_PROMPT = memory_prompts.builtin('image_description').render()


def read_description(settings: Settings, asset: dict[str, Any]) -> str | None:
    """读取已就绪的视觉描述文本；未就绪返回 None。"""
    if asset.get("extraction_status") != "ready" or not asset.get("extracted_relpath"):
        return None
    try:
        path = resolve_within(
            settings.daily_media_dir,
            settings.daily_media_dir / str(asset["extracted_relpath"]),
        )
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (PathSecurityError, OSError):
        return None


#: 缩略图长边上限（像素）。缩略图只服务浏览器预览，模型不吃它。
THUMBNAIL_MAX_EDGE = 480


def resolve_thumbnail(
    settings: Settings, persona_id: str, asset_id: str,
) -> tuple[dict[str, Any], Path]:
    """返回 (资源元数据, 缩略图路径)；生成失败降级返回原件。

    缩略图缓存在 ``thumbs/`` 目录（按 asset_id 键；资源字节不可变，
    不需要失效逻辑）。Pillow 未安装、图片损坏或格式无法解码时退回
    原件——相册浏览不能因为一张坏图整体挂掉。
    """
    asset, path = resolve_content(settings, persona_id, asset_id)
    if asset["kind"] != "image":
        raise NotFound("该资源没有缩略图")
    try:
        from PIL import Image  # 局部导入：依赖缺失时整体降级为原件
    except ImportError:
        return asset, path

    thumb_dir = resolve_within(settings.daily_media_dir, settings.daily_media_dir / "thumbs")
    thumb_dir.mkdir(parents=True, exist_ok=True)
    thumb_path = resolve_within(settings.daily_media_dir, thumb_dir / f"{asset['id']}.jpg")
    if not thumb_path.is_file():
        tmp_path = thumb_dir / f".{asset['id']}.part"
        try:
            with Image.open(path) as image:
                image.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE))
                if image.mode not in {"RGB", "L"}:
                    image = image.convert("RGB")
                image.save(tmp_path, "JPEG", quality=85)
            os.replace(tmp_path, thumb_path)  # 并发请求下原子替换，不留半张图
        except Exception:  # noqa: BLE001 —— 任何解码失败都降级原件
            tmp_path.unlink(missing_ok=True)
            return asset, path
    return asset, thumb_path


def extract_image_description(
    settings: Settings, asset: dict[str, Any], request_model,
) -> str:
    """视觉描述提取管线（用户拍板：描述文本进 T1，蒸馏模型不看图）。

    幂等：``ready`` 直接返回既有描述；``pending`` 才调模型。模型用主聊天
    档案（``assistant_primary``）——用户在配置主聊天模型时会选可识图的
    模型，这是当前对"可用视觉能力"的唯一口径。

    成功写描述文件并把资源置 ``ready``；模型失败/原件缺失置 ``failed`` 并
    抛错，由蒸馏链路决定批次失败（方案 §11.3：明确失败并保留原窗口）。
    """
    if asset.get("kind") != "image":
        raise InvalidRequest(f"资源 {asset['id']} 不是图片")
    existing = read_description(settings, asset)
    if existing is not None and asset.get("extraction_status") == "ready":
        return existing

    status, error_code, description = "failed", "", ""
    relpath: str | None = None
    try:
        url = load_image_data_uri(settings, asset)
        from ..model_profiles import get_chat_profile  # 局部导入避免环
        profile = get_chat_profile(settings, "assistant_primary")
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": memory_prompts.load(settings, "image_description").render()},
                {"type": "image_url", "image_url": {"url": url}},
            ],
        }]
        memory_prompts.check_capacity(profile, messages)
        response = request_model(profile, messages)
        description = str(response.get("content") or "").strip()
        if not description:
            error_code = "empty_description"
            raise Conflict(f"视觉描述提取返回空文本（asset={asset['id']}）")
        description = description[:MAX_DESCRIPTION_CHARS]
        base_dir = resolve_within(settings.daily_media_dir, settings.daily_media_dir / "descriptions")
        base_dir.mkdir(parents=True, exist_ok=True)
        path = resolve_within(
            settings.daily_media_dir, base_dir / f"{asset['id']}.txt")
        path.write_text(description, encoding="utf-8")
        relpath = str(path.relative_to(settings.daily_media_dir))
        status, error_code = "ready", ""
        return description
    except Exception as exc:  # noqa: BLE001 —— 失败细节落库后按原类型抛出
        error_code = error_code or "model_failed"
        if isinstance(exc, (InvalidRequest, Conflict)):
            raise
        raise RuntimeError(f"视觉描述提取失败（asset={asset['id']}）：{exc}") from exc
    finally:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_assets SET extraction_status=?, extracted_relpath=?, "
                    "extraction_version=?, extraction_error_code=? WHERE id=?",
                    (
                        status,
                        relpath,
                        DESCRIPTION_EXTRACTION_VERSION if status == "ready" else None,
                        error_code or None,
                        asset["id"],
                    ),
                )
        finally:
            conn.close()
