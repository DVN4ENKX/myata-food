from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from pydantic import BaseModel

from app.api.deps import MenuEditor
from app.core.config import settings

router = APIRouter(prefix="/admin/upload", tags=["admin:upload"])


class ImageDelete(BaseModel):
    url: str

ALLOWED = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
CONTENT_TYPES = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
    "image/gif": {".gif"},
    "image/avif": {".avif"},
}
_CHUNK_SIZE = 64 * 1024


def _detect_image_ext(header: bytes) -> set[str] | None:
    if header.startswith(b"\xff\xd8\xff"):
        return {".jpg", ".jpeg"}
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return {".png"}
    if header.startswith((b"GIF87a", b"GIF89a")):
        return {".gif"}
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return {".webp"}
    if len(header) >= 12 and header[4:8] == b"ftyp" and header[8:12] in (b"avif", b"avis", b"mif1"):
        return {".avif"}
    return None


@router.post("/image", status_code=status.HTTP_201_CREATED)
async def upload_image(
    _: MenuEditor,
    file: UploadFile = File(...),
) -> dict:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Допустимые форматы: {', '.join(sorted(ALLOWED))}",
        )
    if file.content_type and file.content_type != "application/octet-stream":
        allowed_for_ct = CONTENT_TYPES.get(file.content_type.lower())
        if allowed_for_ct is None or ext not in allowed_for_ct:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Недопустимый тип содержимого изображения",
            )

    limit = settings.max_upload_mb * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Файл больше {settings.max_upload_mb} МБ",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=400, detail="Пустой файл")

    detected = _detect_image_ext(data[:32])
    if detected is None or ext not in detected:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Содержимое файла не соответствует допустимому формату изображения",
        )

    settings.images_path.mkdir(parents=True, exist_ok=True)
    name = f"{secrets.token_hex(12)}{ext}"
    path = settings.images_path / name
    path.write_bytes(data)

    return {
        "url": f"/static/{name}",
        "filename": name,
        "size": len(data),
        "content_type": file.content_type,
    }


@router.delete("/image")
def delete_image(payload: ImageDelete, _: MenuEditor) -> dict:
    name = Path(payload.url).name
    path = (settings.images_path / name).resolve()
    if path.parent == settings.images_path.resolve() and path.exists():
        path.unlink()
    return {"ok": True}
