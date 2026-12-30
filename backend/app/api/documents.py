"""知识库文档管理接口：列表、上传、删除、预览、自定义分类、索引重建与状态。"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import shutil
from pathlib import Path

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse

from ..db import get_db, get_db_optional
from ..db import repository as repo
from ..rag import versioning
from ..rag.jobs import JobCancelled
from ..rag.loader import TEXT_SUFFIXES
from ..rag.service import IndexRebuildInProgress, RAGService
from ..schemas import (
    AiMetaBackfillIn,
    DocumentInfo,
    DocumentMetaBatchIn,
    DocumentMetaIn,
    DocumentPathIn,
    DocumentRenameIn,
    DocumentVersionArchiveIn,
    DocumentVersionRestoreIn,
    DocumentVersionsArchiveOut,
    DocumentVersionsDeleteOut,
    DocumentVersionsOut,
    DocumentVersionsRestoreOut,
    IndexHealth,
    IndexSearchIn,
    IndexStatus,
    UploadCheckOut,
    WebImportHtmlIn,
    WebImportIn,
    WebImportOut,
)
from ..capabilities import require_capability
from .deps import get_service

logger = logging.getLogger(__name__)

# 知识库扩展关闭时所有文档/索引接口统一 409（能力门控，不是隐藏菜单）
router = APIRouter(
    tags=["documents"],
    dependencies=[Depends(require_capability("knowledge_base"))],
)

# 预览内容上限：超长截断（完整内容走下载/本地打开）。
# 2026-08-16 20万→100万：引用「查看原文」要在预览文本里定位，大书截断会让
# 引用定位失效（配合前端 content-visibility 按需渲染，长文本不卡）
PREVIEW_MAX_CHARS = 1_000_000

# 专业查看器格式的 MIME 类型（Windows 注册表猜测不可靠，显式指定）
FILE_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".epub": "application/epub+zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def _resolve_document(service: RAGService, path: str) -> Path:
    """校验相对路径并把文档解析为 data_dir 内的绝对路径（拒绝穿越）。"""
    data_dir = service.settings.data_dir.resolve()
    target = (service.settings.data_dir / path).resolve()
    if target != data_dir and data_dir not in target.parents:
        raise HTTPException(status_code=400, detail="非法路径：超出知识库目录")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return target


@router.get("/documents", response_model=list[DocumentInfo])
def list_documents(
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> list[dict]:
    """列出 data/ 目录下所有支持的知识库文件（附带用户自定义分类）。"""
    docs = service.list_documents()
    try:
        metas = repo.list_document_meta(db)
    except Exception:
        metas = {}
    for doc in docs:
        meta = metas.get(doc.get("relative_path") or "") or {}
        doc["category"] = meta.get("category", "")
        doc["tags"] = meta.get("tags", "")
        doc["description"] = meta.get("description", "")
        doc["auto_tags"] = meta.get("auto_tags", "")
        doc["ai_category"] = meta.get("ai_category", "")
        doc["ai_status"] = meta.get("ai_status", "")
    return docs


@router.put("/documents/data-dir")
def set_data_dir(
    payload: dict,
    request: Request = None,
    db=Depends(get_db),
    service: RAGService = Depends(get_service),
) -> dict:
    """更改知识库数据目录：即时生效并持久化，返回新目录与提示。

    新目录不存在会自动创建；切换后旧索引仍指向旧目录，需要用户
    在界面点击「重建索引」把新目录的文档嵌入 OpenSearch。
    """
    from .fs import require_local_or_token

    require_local_or_token(request)
    raw = (payload or {}).get("path")
    if not raw or not str(raw).strip():
        raise HTTPException(status_code=400, detail="目录路径不能为空")
    from ..config import get_settings
    from ..runtime_config import save_overrides

    settings = get_settings()
    try:
        target = Path(str(raw)).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"目录不可用：{exc}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"不是有效目录：{target}")
    # 保存覆盖（内部会把路径同步到 settings 单例，RAGService 立即读到新值）
    save_overrides(db, {"data_dir": str(target)}, settings=settings)
    service.refresh()
    return {
        "ok": True,
        "data_dir": str(target),
        "hint": "目录已切换。旧索引仍指向原目录，请点击「重建索引」让新目录的文档生效。",
    }


def _pdf_page_data(meta_dir: Path, pdf: Path, page: int) -> dict:
    """按页取文字与 OCR 行框：OCR 页缓存优先，PDF 原生文本层兜底。"""
    from ..rag.paddle_ocr import _file_key

    cache_root = Path(meta_dir) / "ocr_cache"
    key = _file_key(pdf)
    # 缓存按管线版本分账；升级后旧页仍在，倒序取最新版本目录
    for cache_file in sorted(
        cache_root.glob(f"*/{key}/p{page:04d}_d*.json"), reverse=True
    ):
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        markdown = str(data.get("markdown") or "").strip()
        if markdown:
            lines = data.get("lines")
            return {
                "text": markdown,
                "source": "ocr",
                "lines": lines if isinstance(lines, list) else [],
                "width": int(data.get("width") or 0),
                "height": int(data.get("height") or 0),
            }
    try:
        import pymupdf

        with pymupdf.open(str(pdf)) as doc:
            if 1 <= page <= doc.page_count:
                text = doc[page - 1].get_text("text").strip()
                if text:
                    return {
                        "text": text,
                        "source": "native",
                        "lines": [],
                        "width": 0,
                        "height": 0,
                    }
    except Exception as exc:  # noqa: BLE001 - 兜底失败按无文字返回
        logger.warning("读取 PDF 原生文字失败（%s 第 %s 页）：%s", pdf.name, page, exc)
    return {"text": "", "source": "", "lines": [], "width": 0, "height": 0}


def _pdf_page_text(meta_dir: Path, pdf: Path, page: int) -> tuple[str, str]:
    """兼容旧调用：只返回 (text, source)。"""
    data = _pdf_page_data(meta_dir, pdf, page)
    return str(data.get("text") or ""), str(data.get("source") or "")


@router.get("/documents/page-text")
def document_page_text(
    path: str = Query(..., description="文档相对路径"),
    page: int = Query(..., ge=1, description="页码（1 起）"),
    service: RAGService = Depends(get_service),
) -> dict:
    """单页文字：扫描版 PDF 没有文本层，用解析阶段的 OCR 页缓存兜底。

    返回 OCR 文字（Markdown）与行级像素框（lines + width/height），
    查看器用行框在页面上叠加透明可划选文字层；原生文本层页面 lines 为空。
    """
    target = _resolve_document(service, path)
    if target.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="仅支持 PDF")
    data = _pdf_page_data(service.settings.meta_dir, target, page)
    return {
        "page": page,
        "text": data["text"],
        "source": data["source"],
        "chars": len(data["text"]),
        "lines": data["lines"],
        "width": data["width"],
        "height": data["height"],
    }


@router.get("/documents/preview")
def preview_document(
    path: str = Query(..., description="文档相对路径"),
    service: RAGService = Depends(get_service),
) -> dict:
    """预览文档内容：md/txt 返回原文，pdf/docx/epub/xlsx/csv 提取文本。

    kind=markdown 时前端按 Markdown 渲染，否则按纯文本展示；
    超过 20 万字符截断并标记 truncated。
    """
    data_dir = service.settings.data_dir.resolve()
    target = _resolve_document(service, path)
    suffix = target.suffix.lower()
    try:
        if suffix in TEXT_SUFFIXES:
            # GBK/GB18030 中文书按 utf-8 读会乱码（errors=ignore 丢字节）
            from ..rag.loader import read_text_robust

            content = read_text_robust(target)
            kind = "markdown" if suffix in (".md", ".markdown") else "text"
        else:
            # 复用索引加载器提取文本（pdf 不走布局模式，预览要快）
            from ..rag.loader import load_documents

            rel = target.relative_to(data_dir).as_posix()
            docs = load_documents(
                service.settings.data_dir, {rel}, layout_pdf=False
            )
            content = "\n\n".join(d.page_content for d in docs)
            kind = "text" if suffix in (".csv", ".xlsx") else "markdown"
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"文档解析失败：{exc}")
    truncated = len(content) > PREVIEW_MAX_CHARS
    return {
        "name": target.name,
        "relative_path": path,
        "suffix": suffix,
        "kind": kind,
        "content": content[:PREVIEW_MAX_CHARS],
        "char_count": len(content),
        "truncated": truncated,
    }


@router.get("/images")
def get_ocr_image(
    path: str = Query(..., description="相对 meta_dir 的 OCR 图片路径"),
    service: RAGService = Depends(get_service),
) -> FileResponse:
    """提供 PP-Structure 裁剪图片（仅 meta_dir/ocr_cache 下，防路径穿越）。"""
    root = (service.settings.meta_dir / "ocr_cache").resolve()
    target = (service.settings.meta_dir / path).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=400, detail="不支持的图片格式")
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type)


@router.get("/documents/file/{relative_path:path}")
def get_document_file(
    relative_path: str,
    service: RAGService = Depends(get_service),
) -> FileResponse:
    """返回文档原始字节（pdf.js / epub.js / docx-preview 等专业查看器用）。

    只读，复用预览端点的路径校验（拒绝穿越、限 data_dir 内）。
    """
    target = _resolve_document(service, relative_path)
    suffix = target.suffix.lower()
    media_type = FILE_MEDIA_TYPES.get(suffix)
    if media_type is None and suffix not in TEXT_SUFFIXES | {".csv", ".doc"}:
        # 非查看器目标格式也允许下载（列表里能看到的都算），但显式二进制流
        media_type = "application/octet-stream"
    return FileResponse(target, media_type=media_type, filename=target.name)


@router.get("/documents/meta")
def get_documents_meta(db=Depends(get_db)) -> dict:
    """全部文档的自定义分类元数据：{relative_path: {category, tags, notes}}。"""
    try:
        return repo.list_document_meta(db)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取文档元数据失败：{exc}")


@router.put("/documents/meta")
def save_document_meta(payload: DocumentMetaIn, db=Depends(get_db)) -> dict:
    """保存某个文档的分类/标签/备注/简介，返回全量元数据。"""
    try:
        repo.upsert_document_meta(
            db,
            payload.relative_path,
            category=payload.category,
            tags=payload.tags,
            notes=payload.notes,
            description=payload.description,
        )
        return repo.list_document_meta(db)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"保存文档元数据失败：{exc}")


@router.put("/documents/meta/batch")
def save_document_meta_batch(
    payload: DocumentMetaBatchIn,
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> dict:
    """批量维护分类/标签：只对显式传入的字段生效（分类空串=清空）。

    - category=None 不改分类；replace_tags 非 None 时整体替换标签，
      否则按「先移除、再添加」在现有标签上增删（改名/合并 = 移除旧 + 添加新）；
    - 不在知识库中的路径跳过并在 skipped 中返回；
    - 返回更新数量与全量元数据（前端一次刷新即可同步缓存）。
    """
    if (
        payload.category is None
        and payload.replace_tags is None
        and not payload.add_tags
        and not payload.remove_tags
    ):
        raise HTTPException(status_code=400, detail="没有可应用的更改")
    existing = {str(d.get("relative_path") or "") for d in service.list_documents()}
    paths: list[str] = []
    skipped: list[str] = []
    for raw in payload.relative_paths:
        path = str(raw or "").strip()
        if not path or path in paths or path in skipped:
            continue
        (paths if path in existing else skipped).append(path)
    if not paths:
        raise HTTPException(status_code=404, detail="所选文档均不在知识库中")
    try:
        updated = repo.batch_update_document_meta(
            db,
            paths,
            category=payload.category,
            add_tags=payload.add_tags,
            remove_tags=payload.remove_tags,
            replace_tags=payload.replace_tags,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"批量保存文档元数据失败：{exc}")
    return {
        "updated": updated,
        "skipped": skipped,
        "metas": repo.list_document_meta(db),
    }


@router.post("/documents/meta/adopt-ai-category")
def adopt_ai_category(payload: DocumentPathIn, db=Depends(get_db)) -> dict:
    """采纳 AI 建议分类（用户点击确认后才覆盖人工分类字段）。"""
    try:
        category = repo.adopt_ai_category(db, payload.relative_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"采纳 AI 分类失败：{exc}")
    if not category:
        raise HTTPException(status_code=404, detail="该文档没有待采纳的 AI 分类建议")
    return {"category": category, "metas": repo.list_document_meta(db)}


@router.post("/documents/meta/ignore-ai-category")
def ignore_ai_category(payload: DocumentPathIn, db=Depends(get_db)) -> dict:
    """忽略 AI 建议分类：只清建议，人工分类不动。"""
    try:
        ignored = repo.ignore_ai_category(db, payload.relative_path)
        return {"ignored": ignored, "metas": repo.list_document_meta(db)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"忽略 AI 分类失败：{exc}")


def _require_document(service: RAGService, relative_path: str) -> None:
    existing = {str(d.get("relative_path") or "") for d in service.list_documents()}
    if relative_path not in existing:
        raise HTTPException(status_code=404, detail="文档不存在")


@router.post("/documents/ai-meta/regenerate")
def regenerate_document_ai_meta(
    payload: DocumentPathIn,
    service: RAGService = Depends(get_service),
) -> dict:
    """重新生成单个文档的 AI 简介/标签/分类（后台队列）。"""
    _require_document(service, payload.relative_path)
    return service.start_ai_meta_backfill(
        [payload.relative_path], only_missing=False, reason="regenerate"
    )


@router.post("/documents/ai-meta/backfill")
def backfill_document_ai_meta(
    payload: AiMetaBackfillIn,
    service: RAGService = Depends(get_service),
) -> dict:
    """批量补全 AI 元数据（默认只补未生成的文档）。"""
    return service.start_ai_meta_backfill(
        payload.paths, only_missing=payload.only_missing, reason="backfill"
    )


@router.get("/documents/ai-meta/status")
def document_ai_meta_status(service: RAGService = Depends(get_service)) -> dict:
    """AI 元数据生成进度（知识库页轮询）。"""
    return service.ai_meta_state()


def _build_upload_check(service: RAGService, db, checks: list[dict]) -> dict:
    """把 service 的原始冲突报告补上 would_replace / suggested_version_no。"""
    from ..rag.versioning import suggest_next_version

    files_out = []
    for item in checks:
        same = [x for x in item["conflicts"] if x["kind"] == "same_name"]
        existing: list[str] = []
        if same and db is not None:
            try:
                existing = [
                    v["version_no"]
                    for v in repo.list_document_versions(
                        db, same[0]["existing_relative_path"]
                    )
                ]
            except Exception:
                existing = []
        files_out.append(
            {
                "file_name": item["file_name"],
                "would_replace": bool(same),
                "suggested_version_no": suggest_next_version(existing),
                "conflicts": item["conflicts"],
            }
        )
    return {
        "files": files_out,
        "has_conflict": any(f["conflicts"] for f in files_out),
    }


@router.post("/documents/upload", response_model=list[DocumentInfo] | UploadCheckOut)
def upload_documents(
    response: Response,
    files: list[UploadFile] = File(..., description="支持 txt/md/csv/docx/xlsx/pdf"),
    dry_run: bool = Form(False, description="只做查重预检，不落盘"),
    conflict_policy: str = Form("ask", description="ask=有冲突时 409 / proceed=确认后放行"),
    archive_version_no: str | None = Form(None, description="同名重传时旧文件的归档版本号"),
    archive_note: str = Form("", description="归档备注（可选）"),
    async_ingest: bool = Form(
        True,
        description="落盘即返回，解析+嵌入转后台线程（进度见 /api/index/health 的 ingest 字段）",
    ),
    service: RAGService = Depends(get_service),
    db=Depends(get_db_optional),
):
    """上传一个或多个文档，并增量更新索引（带查重与同名归档）。

    - 无冲突：200 + 文档列表（老契约不变）；
    - 有冲突且 policy=ask：409，detail={"code":"upload_conflict","files":[...]}，零写入；
    - 同名重传（policy=proceed）：旧文件归档到 data_versions/，需 archive_version_no；
    - dry_run=true：只返回查重报告，不落盘；
    - async_ingest=true（默认）：文件落盘后立即返回，增量索引由后台线程执行
      （大 PDF 的 PP-Structure 解析 + BGE 嵌入可达分钟级，不能挂在 HTTP 请求上；
      响应头 X-Zhiwen-Index-Async: 1 标记该模式，前端据此轮询 /api/index/health）。
    """
    version_no = (archive_version_no or "").strip()
    # 同名 + 版本号已被占用 → 提前 409（避免文件已归档才失败）
    if conflict_policy == "proceed" and version_no:
        if db is None:
            raise HTTPException(
                status_code=409, detail="数据库未连接，无法归档历史版本，请检查 MySQL 后重试"
            )
        for f in files:
            name = Path(f.filename or "").name
            if (service.settings.data_dir / name).exists() and repo.version_no_exists(
                db, name, version_no
            ):
                raise HTTPException(status_code=409, detail=f"版本号 {version_no} 已存在")

    try:
        outcome = service.add_documents(
            files,
            dry_run=dry_run,
            conflict_policy=conflict_policy,
            archive_version_no=version_no or None,
            archive_note=archive_note,
            defer_index=async_ingest,
        )
    except IndexRebuildInProgress:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"上传失败：{exc}")

    if outcome.mode == "dry_run":
        return _build_upload_check(service, db, outcome.conflicts)
    if outcome.mode == "conflict":
        report = _build_upload_check(service, db, outcome.conflicts)
        raise HTTPException(
            status_code=409,
            detail={"code": "upload_conflict", "message": "检测到上传冲突，请确认后继续", **report},
        )
    if outcome.index_pending:
        # 解析器升级待重建：文件已落盘但本次不会进入索引
        response.headers["X-Zhiwen-Index-Pending"] = "1"
    if outcome.index_deferred and outcome.mode == "committed":
        # 落盘即返回；增量索引在后台线程执行，前端轮询 /api/index/health
        service.start_background_ingest(reason="upload")
        response.headers["X-Zhiwen-Index-Async"] = "1"

    # committed：落归档版本行（同名重传的旧文件）
    if outcome.archived:
        if db is None:
            raise HTTPException(
                status_code=409, detail="数据库未连接，无法归档历史版本，请检查 MySQL 后重试"
            )
        for item in outcome.archived:
            try:
                repo.add_document_version(
                    db,
                    doc_relative_path=item["doc_relative_path"],
                    version_no=item["version_no"],
                    file_name=item["file_name"],
                    original_name=item["original_name"],
                    size=item["size"],
                    note=item["note"],
                )
            except Exception as exc:
                raise HTTPException(status_code=409, detail=f"归档版本写入失败：{exc}")
    return outcome.documents


_HEADER_PREFIXES = ("> 抓取时间：", "> 来源：")


def _strip_clip_header(markdown: str) -> str:
    """去掉来源/抓取时间行：同一页面在不同时间、不同重定向下落点时正文应视为相同。"""
    return "\n".join(
        line
        for line in (markdown or "").splitlines()
        if not line.startswith(_HEADER_PREFIXES)
    )


def _commit_web_clip(
    service: RAGService,
    db,
    clip,
    *,
    archive_note: str,
    response: Response,
) -> WebImportOut:
    """网页剪藏的公共入库段：查重 → 同名归档 → 落盘 → 后台索引。"""
    from ..rag.versioning import suggest_next_version

    raw = clip.markdown.encode("utf-8")
    name = clip.filename
    conflicts = service.dedup.check(name, raw)

    # 内容完全相同（同 URL 未变化或别处已收录）：不重复写入，直接告知已有文档
    identical = next((c for c in conflicts if c["kind"] == "identical"), None)
    if identical:
        existing = identical.get("existing_relative_path") or name
        return WebImportOut(
            status="duplicate",
            relative_path=existing,
            title=clip.title,
            char_count=clip.char_count,
            duplicate_of=existing,
        )

    # 文件名相同但时间戳不同会绕过上面的 sha256 比对：按「去掉抓取时间」的正文再比一次
    same_conflict = next((c for c in conflicts if c["kind"] == "same_name"), None)
    if same_conflict is not None:
        existing_rel = same_conflict.get("existing_relative_path") or name
        data_dir = service.settings.data_dir.resolve()
        existing_path = (data_dir / existing_rel).resolve()
        if (
            data_dir in existing_path.parents
            and existing_path.suffix.lower() in (".md", ".markdown")
            and existing_path.is_file()
        ):
            try:
                previous = existing_path.read_text(encoding="utf-8")
            except OSError:
                previous = ""
            if previous and _strip_clip_header(previous) == _strip_clip_header(
                clip.markdown
            ):
                return WebImportOut(
                    status="duplicate",
                    relative_path=existing_rel,
                    title=clip.title,
                    char_count=clip.char_count,
                    duplicate_of=existing_rel,
                )

    same_name = same_conflict is not None
    version_no = None
    if same_name:
        if db is None:
            raise HTTPException(
                status_code=409,
                detail="数据库未连接，无法把旧剪藏归档为历史版本，请检查 MySQL 后重试",
            )
        try:
            existing_versions = [
                row["version_no"] for row in repo.list_document_versions(db, name)
            ]
        except Exception:
            existing_versions = []
        version_no = suggest_next_version(existing_versions)

    # 复用上传统一入口：查重/同名归档/落盘都由 add_documents 负责
    upload = UploadFile(file=io.BytesIO(raw), filename=name)
    try:
        outcome = service.add_documents(
            [upload],
            conflict_policy="proceed",
            archive_version_no=version_no,
            archive_note=(archive_note or "网页剪藏更新").strip(),
            defer_index=True,
        )
    except IndexRebuildInProgress:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if outcome.archived:
        for item in outcome.archived:
            try:
                repo.add_document_version(
                    db,
                    doc_relative_path=item["doc_relative_path"],
                    version_no=item["version_no"],
                    file_name=item["file_name"],
                    original_name=item["original_name"],
                    size=item["size"],
                    note=item["note"],
                )
            except Exception as exc:
                raise HTTPException(status_code=409, detail=f"归档版本写入失败：{exc}")

    service.start_background_ingest(reason="web_clip")
    response.headers["X-Zhiwen-Index-Async"] = "1"

    warnings = [
        conflict["message"]
        for conflict in conflicts
        if conflict["kind"] in ("similar_name", "near_duplicate") and conflict.get("message")
    ]
    return WebImportOut(
        status="replaced" if outcome.archived else "imported",
        relative_path=name,
        title=clip.title,
        char_count=clip.char_count,
        archived_version_no=version_no,
        warnings=warnings,
    )


@router.post("/documents/import-url", response_model=WebImportOut)
def import_web_page(
    payload: WebImportIn,
    response: Response,
    service: RAGService = Depends(get_service),
    db=Depends(get_db_optional),
):
    """网页剪藏：抓取 URL 正文存为 Markdown，并走上传统一查重/归档/后台索引。

    - 首次导入 → `imported`；
    - 同一 URL 再次剪藏且内容有变 → 旧文件归档为历史版本，`replaced`；
    - 内容已存在（sha256 相同，含同 URL 未变化）→ `duplicate`，零写入；
    - 解析+嵌入转后台线程（响应头 X-Zhiwen-Index-Async: 1，前端轮询索引健康）。
    """
    from ..rag.webclip import WebClipError, clip_url

    try:
        clip = clip_url(payload.url, title=payload.title)
    except WebClipError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _commit_web_clip(
        service, db, clip, archive_note=payload.archive_note, response=response
    )


@router.post("/documents/import-html", response_model=WebImportOut)
def import_web_html(
    payload: WebImportHtmlIn,
    response: Response,
    service: RAGService = Depends(get_service),
    db=Depends(get_db_optional),
):
    """粘贴导入：浏览器里复制页面，正文 HTML/纯文本直接入库。

    不经过服务端抓取，因此能覆盖登录墙、JS 渲染与反爬拦截；只保存提取后的
    Markdown。来源优先级：请求里的 url → 页面 canonical/og:url → 「手动粘贴」。
    """
    import html as html_lib

    from ..rag.webclip import WebClipError, clip_html, validate_url

    html_source = (payload.html or "").strip()
    text_source = (payload.text or "").strip()
    if payload.url and payload.url.strip():
        try:
            validate_url(payload.url)
        except WebClipError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if not html_source and not text_source:
        raise HTTPException(
            status_code=400, detail="没有可导入的内容：请粘贴网页 HTML 或正文文本"
        )
    # HTML 优先；复制到的 DOM 是空壳（提取不到正文）时退回纯文本
    candidates: list[str] = []
    if html_source:
        candidates.append(html_source)
    if text_source:
        # 纯文本按空行还原段落（整段塞 <pre> 会变成代码块，影响展示与切分）
        normalized = text_source.replace("\r\n", "\n").replace("\r", "\n")
        paragraphs = [part.strip() for part in normalized.split("\n\n") if part.strip()]
        body = "".join(f"<p>{html_lib.escape(part)}</p>" for part in paragraphs)
        candidates.append(f"<html><body>{body}</body></html>")
    clip = None
    last_error: WebClipError | None = None
    for markup in candidates:
        try:
            clip = clip_html(markup, (payload.url or "").strip(), title=payload.title)
            break
        except WebClipError as exc:
            last_error = exc
    if clip is None:
        raise HTTPException(
            status_code=400,
            detail=str(last_error) if last_error else "没有可导入的内容",
        )
    return _commit_web_clip(
        service, db, clip, archive_note=payload.archive_note, response=response
    )


@router.post("/documents/rename", response_model=list[DocumentInfo])
def rename_document_endpoint(
    payload: DocumentRenameIn,
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> list[dict]:
    """重命名知识库文档（重名 / 非法名拒绝；改名后该书重嵌走后台线程）。"""
    try:
        return versioning.rename_document(
            service,
            db,
            relative_path=payload.relative_path,
            new_name=payload.new_name,
            defer_index=True,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IndexRebuildInProgress:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"重命名失败：{exc}")


@router.get("/documents/versions", response_model=DocumentVersionsOut)
def list_document_versions_endpoint(
    path: str = Query(..., description="文档相对路径"),
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> dict:
    """某文档的版本列表（当前版本 + 历史版本）。"""
    try:
        return versioning.list_versions(service, db, path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取版本列表失败：{exc}")


@router.post("/documents/versions/archive", response_model=DocumentVersionsArchiveOut)
def archive_document_version_endpoint(
    payload: DocumentVersionArchiveIn,
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> dict:
    """把 source 文档归档为 target 文档的历史版本（移出检索、保留文件）。"""
    try:
        return versioning.archive_as_version(
            service,
            db,
            source_path=payload.source_path,
            target_path=payload.target_path,
            version_no=payload.version_no,
            note=payload.note,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IndexRebuildInProgress:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"归档失败：{exc}")


@router.post(
    "/documents/versions/{version_id}/restore", response_model=DocumentVersionsRestoreOut
)
def restore_document_version_endpoint(
    version_id: int,
    payload: DocumentVersionRestoreIn,
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> dict:
    """恢复某历史版本为当前（当前版本归档为 new_version_no，两者交换；重嵌走后台线程）。"""
    try:
        return versioning.restore_version(
            service,
            db,
            version_id=version_id,
            new_version_no=payload.new_version_no,
            note=payload.note,
            defer_index=True,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IndexRebuildInProgress:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"恢复失败：{exc}")


@router.delete("/documents/versions/{version_id}", response_model=DocumentVersionsDeleteOut)
def delete_document_version_endpoint(
    version_id: int,
    service: RAGService = Depends(get_service),
    db=Depends(get_db),
) -> dict:
    """彻底删除某历史版本（归档文件 + 版本行）。"""
    try:
        return versioning.delete_version(service, db, version_id=version_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"删除版本失败：{exc}")


@router.delete("/documents/{relative_path:path}", response_model=list[DocumentInfo])
def delete_document(
    relative_path: str,
    purge_versions: bool = Query(False, description="同时删除该文档的全部历史版本"),
    service: RAGService = Depends(get_service),
    db=Depends(get_db_optional),
) -> list[dict]:
    """删除知识库文件并移除其向量块（per-doc 增量维护，无需全量重建）。"""
    try:
        service.delete_document(relative_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IndexRebuildInProgress:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"删除失败：{exc}")
    if db is not None:
        try:
            repo.delete_document_meta(db, relative_path)
        except Exception as exc:
            logger.warning("清理文档元数据失败：%s", exc)
    if purge_versions and db is not None:
        try:
            repo.delete_document_versions_all(db, relative_path)
            root = versioning.versions_dir(service.settings).resolve()
            vdir = (root / relative_path).resolve()
            if root in vdir.parents:  # 防路径穿越
                shutil.rmtree(vdir, ignore_errors=True)
        except Exception as exc:
            logger.warning("清理历史版本失败：%s", exc)
    return service.list_documents()


@router.post("/index/rebuild")
def rebuild_index(
    request: Request,
    model: str | None = Query(
        None, description="目标 embedding 模型条目 id（缺省=当前激活模型）"
    ),
    service: RAGService = Depends(get_service),
) -> dict:
    """后台全量重建（蓝绿切换；重建期间旧索引继续服务检索）。

    POST 立即返回；进度见 /index/health 的 rebuild 字段。解析器升级后需显式调用。
    model 指定其他模型时为其单独构建索引（构建期间当前服务索引不变）。
    """
    logger.info(
        "索引重建请求来源：client=%s model=%s ua=%s referer=%s",
        request.client.host if request.client else "?",
        model or "-",
        request.headers.get("user-agent", "")[:120],
        request.headers.get("referer", "")[:200],
    )
    if request.headers.get("X-Zhiwen-Rebuild") != "confirm":
        raise HTTPException(
            status_code=400,
            detail="重建需要显式确认：请从知识库页点击「重建索引」，或带 X-Zhiwen-Rebuild: confirm 请求头",
        )
    try:
        return service.start_background_rebuild(force=True, model_id=model)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"启动重建失败：{exc}")


@router.get("/index/status", response_model=IndexStatus)
def index_status(service: RAGService = Depends(get_service)) -> dict:
    """查看索引状态：向量条数、文本块数、数据目录。"""
    try:
        return service.index_status()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"获取状态失败：{exc}")


@router.get("/index/health", response_model=IndexHealth)
def index_health(service: RAGService = Depends(get_service)) -> dict:
    """索引健康：账本指纹 vs 当前目录（待增量/已删除/最近构建时间）。"""
    try:
        return service.index_health()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"获取索引健康失败：{exc}")


@router.post("/index/search")
def search_index(
    question: str = Query(..., description="检索问题"),
    payload: IndexSearchIn | None = Body(default=None),
    service: RAGService = Depends(get_service),
) -> dict:
    """只读检索（不调用生成模型），用于解析/检索质量评测与调试。

    body 可选 `{"paths": [...]}`：只在给定文档范围内检索（知识库页
    「分类/标签筛选 → 范围内检索」），路径会按当前知识库文件校验。
    """
    requested = [
        str(raw or "").strip()
        for raw in (payload.paths if payload else [])
        if str(raw or "").strip()
    ]
    scope_paths: list[str] | None = None
    if requested:
        existing = {str(d.get("relative_path") or "") for d in service.list_documents()}
        scope_paths = [path for path in dict.fromkeys(requested) if path in existing]
        if not scope_paths:
            raise HTTPException(
                status_code=400, detail="检索范围为空：所选文档均不在知识库中"
            )
    try:
        docs = service.retrieve_locked(question, scope_paths=scope_paths)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"检索失败：{exc}")
    return {
        "question": question,
        "scope": {
            "count": len(scope_paths or []),
            "paths": scope_paths or [],
        },
        "results": [
            {
                "content": (doc.page_content or "")[:900],
                "source": doc.metadata.get("source"),
                "page": doc.metadata.get("page"),
                "pages": doc.metadata.get("pages"),
                "relative_path": doc.metadata.get("relative_path"),
                "score": doc.metadata.get("rerank_score")
                or doc.metadata.get("parent_score"),
                "images": (doc.metadata.get("image_refs") or [])[:6],
                "highlight": (doc.metadata.get("highlight") or [])[:3],
            }
            for doc in docs
        ],
    }


@router.get("/index/stats")
def index_stats(
    top: int = Query(20, ge=1, le=100, description="按文档块数分布的 Top N"),
    service: RAGService = Depends(get_service),
) -> dict:
    """原生聚合：按文档块数分布 + 解析后端分布（只读，不触发索引维护）。"""
    try:
        return service.index_stats(top=top)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取索引分布失败：{exc}")


@router.get("/documents/related")
def related_documents(
    path: str = Query(..., description="文档相对路径"),
    limit: int = Query(5, ge=1, le=20),
    service: RAGService = Depends(get_service),
) -> dict:
    """more_like_this 相关文档：同库相似块按文档折叠，返回最佳片段。"""
    try:
        return service.document_related(path, limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"查找相关文档失败：{exc}")


@router.get("/documents/tag-suggestions")
def document_tag_suggestions(
    path: str = Query(..., description="文档相对路径"),
    size: int = Query(10, ge=1, le=30),
    service: RAGService = Depends(get_service),
) -> dict:
    """significant_text 标签候选：该文档相对全库的显著词。"""
    try:
        return service.document_tag_suggestions(path, size=size)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"生成标签建议失败：{exc}")


@router.post("/index/reparse")
def reparse_index_file(
    path: str = Query(..., description="文档相对路径"),
    service: RAGService = Depends(get_service),
) -> dict:
    """只重新解析/重嵌指定文件（缓存优先；用于重试 fallback 页或单文件修复）。"""
    try:
        return service.reparse_file(path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except JobCancelled:
        raise HTTPException(status_code=409, detail="任务已取消")
    except IndexRebuildInProgress:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"单文件重解析失败：{exc}")


@router.post("/index/refresh", response_model=IndexHealth)
def refresh_index(service: RAGService = Depends(get_service)) -> dict:
    """应用增量索引（后台任务）：按指纹 diff 重嵌新增/变化文件，清理磁盘已删除项。

    大库增量（扫描 PDF 的 OCR + 嵌入）可持续数十分钟：同步执行会长期占住
    请求线程，期间再次点击会因索引锁被占而静默跳过（2026-12-09 实测：首次
    点击在跑，第二次返回 200 却什么都没做）。改为后台线程执行，进度经
    health.ingest 轮询；重复点击返回"已在运行"而不是假成功。
    """
    if getattr(service, "parse_upgrade_pending", lambda: False)():
        raise HTTPException(
            status_code=409,
            detail="解析器已升级，需要全量重建：请点击「重建索引」或 POST /api/index/rebuild",
        )
    result = service.start_background_ingest(reason="manual")
    if result.get("skip_reason") == "index_busy":
        raise HTTPException(
            status_code=409, detail="索引正在后台重建，请等待完成后再应用增量"
        )
    return service.index_health()


@router.get("/index/jobs")
def list_index_jobs(limit: int = 50, service: RAGService = Depends(get_service)) -> dict:
    """索引任务历史（最近 N 条，含状态/阶段/进度/错误/耗时）。"""
    return {"jobs": service.list_jobs(limit=max(1, min(int(limit), 100)))}


@router.post("/index/jobs/{job_id}/cancel")
def cancel_index_job(job_id: str, service: RAGService = Depends(get_service)) -> dict:
    """请求取消运行中的索引任务（协作式：下一个解析/嵌入检查点退出）。"""
    result = service.cancel_job(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail="任务已结束，无法取消")
    return {"ok": True, "job": result.get("job")}


@router.delete("/index/jobs/{job_id}")
def delete_index_job(job_id: str, service: RAGService = Depends(get_service)) -> dict:
    """删除一条已结束的索引任务记录（失败/取消/完成均可；运行中的任务先取消）。"""
    result = service.delete_job(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail="任务仍在运行，请先取消或等待结束")
    return result


@router.delete("/index/jobs")
def clear_index_jobs(service: RAGService = Depends(get_service)) -> dict:
    """清空已结束的索引任务记录，运行中的任务保留（仍可查看进度/取消）。"""
    return service.clear_finished_jobs()
