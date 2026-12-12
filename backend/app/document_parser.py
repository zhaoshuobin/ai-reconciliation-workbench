"""多模态单据文件解析器（PDF + 图片/微信截图）。

- PDF：使用 ``pypdf`` 离线提取全文，开箱即用；
- 图片/微信截图：通过标准 OpenAI 兼容 Vision API（配置 ``LLM_API_KEY`` 与 ``LLM_VISION_MODEL``）
  原样转录文字，严禁视觉模型算账或自动改错别字。
"""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv
from pypdf import PdfReader

from app.schemas import DocumentParseResponse

load_dotenv()

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10MB
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
ALLOWED_PDF_EXTENSIONS = {".pdf"}

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

_VISION_PROMPT = (
    "请原样转录这张采购单/微信下单截图中的所有文字信息（客户、商品名称、数量、单位、单价、总价）。"
    "严格要求：1) 只输出纯文本；2) 严禁自行算账或修改总价；3) 严禁纠正原文中的错别字。"
)


class DocumentParseError(RuntimeError):
    """上传单据校验或解析失败时抛出的异常。"""


def parse_pdf_bytes(content: bytes) -> str:
    """使用 pypdf 逐页提取 PDF 文本。"""
    try:
        reader = PdfReader(io.BytesIO(content))
        parts = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as exc:
        raise DocumentParseError(f"PDF 解析失败：{exc}") from exc

    text = "\n".join(part for part in parts if part).strip()
    if not text:
        raise DocumentParseError("PDF 中未提取到文本（可能是纯扫描图片型 PDF）")
    return text


def _resolve_api_key() -> str:
    for env_name in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(env_name, "").strip()
        if value:
            return value
    raise DocumentParseError(
        "图片识别需要配置视觉大模型 API Key：请在 .env 中设置 LLM_API_KEY（或 OPENAI_API_KEY）与 LLM_VISION_MODEL"
    )


def parse_image_with_api(content: bytes, suffix: str, timeout: int = 45) -> str:
    """将图片编码为 data URI，调用 OpenAI 兼容 Vision API 原样转录文字。"""
    api_key = _resolve_api_key()
    base_url = os.getenv("LLM_VISION_BASE_URL") or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
    base_url = base_url.strip().rstrip("/")
    model = os.getenv("LLM_VISION_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"

    mime = _MIME_BY_EXT.get(suffix.lower(), "image/png")
    b64 = base64.b64encode(content).decode("ascii")
    data_uri = f"data:{mime};base64,{b64}"

    try:
        resp = httpx.post(
            f"{base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "temperature": 0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": _VISION_PROMPT},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        text = str(body["choices"][0]["message"]["content"] or "").strip()
    except httpx.HTTPError as exc:
        raise DocumentParseError(f"调用视觉模型 API 失败：{exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise DocumentParseError(f"视觉模型 API 响应结构异常：{exc}") from exc

    if not text:
        raise DocumentParseError("视觉模型未从图片中识别到任何文字")
    return text


def parse_uploaded_document(filename: str, content: bytes) -> DocumentParseResponse:
    """校验上传文件大小与格式，并分发到 PDF 或 Vision API 解析器。"""
    if not content:
        raise DocumentParseError("上传文件为空")
    if len(content) > MAX_UPLOAD_BYTES:
        raise DocumentParseError("上传文件超过 10MB 大小限制")

    suffix = Path(filename or "").suffix.lower()
    if suffix in ALLOWED_PDF_EXTENSIONS:
        text = parse_pdf_bytes(content)
        return DocumentParseResponse(
            filename=filename,
            file_type="pdf",
            parser_engine="pypdf",
            extracted_text=text,
        )

    if suffix in ALLOWED_IMAGE_EXTENSIONS:
        text = parse_image_with_api(content, suffix=suffix)
        return DocumentParseResponse(
            filename=filename,
            file_type="image",
            parser_engine="api_vision",
            extracted_text=text,
        )

    raise DocumentParseError("不支持的文件格式，仅支持 PDF 及 PNG/JPG/WEBP/BMP 图片")
