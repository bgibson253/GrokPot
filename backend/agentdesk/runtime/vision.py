"""Vision: load an image and ask a vision-capable model about it (v3 §10).

``view_image`` is registered on the toolkit (never in ``tools.py``) and is available to
every agent kind. It accepts a workspace-relative path, a skill file, an absolute path
inside either root, or an ``http(s)`` URL, and answers with whatever the model says.

Model choice, in order: the agent's own model when the catalog tags it vision-capable,
then ``settings.vision_model``, then the first vision-capable model of a configured
provider. When nothing can see, the tool says so instead of guessing — a silently
dropped image reads to the agent as "I looked and there was nothing there".
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .. import config
from ..providers import catalog, registry
from ..providers.base import ProviderError, image_part, text_part
from . import toolkit
from . import skills as skills_runtime

log = logging.getLogger("agentdesk.vision")

#: Hard cap on an image: base64 grows it by a third again, and the payload has to fit
#: in one request to the model.
MAX_IMAGE_BYTES = 8 * 1024 * 1024

DEFAULT_QUESTION = "Describe this image in detail, including any text."

VISION_SYSTEM = (
    "You describe images for another AI agent that cannot see them. Be concrete and "
    "complete: layout, objects, colours, and every piece of readable text transcribed "
    "verbatim. If the image is a screenshot, describe the UI and quote the visible "
    "labels. Say plainly when something is unreadable rather than guessing."
)

#: Extension → media type. Anything else is refused: these are the formats every
#: vision model in the catalog accepts.
MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

#: Leading bytes → media type, for URLs and files whose extension lies.
MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


class VisionError(ValueError):
    """A bad image, an unreachable URL, or no model that can see."""


@dataclass
class LoadedImage:
    media_type: str
    data: str  # base64
    source: str
    size_bytes: int

    def as_part(self) -> dict[str, Any]:
        return image_part(self.media_type, self.data)


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def _roots(workspace: Path | None) -> list[Path]:
    """Directories an agent may read images from, most specific first."""
    settings = config.get_settings()
    candidates: list[Path] = []
    if workspace is not None:
        candidates.append(workspace)
    else:
        candidates.append(settings.resolved_workspace_root())
    try:
        candidates.append(skills_runtime.skills_root())
    except Exception as exc:  # noqa: BLE001 - a bad skills path must not block the tool
        log.debug("skills root unavailable: %s", exc)
    out: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:  # pragma: no cover - unreadable mount
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def resolve_path(raw: str, workspace: Path | None = None) -> Path:
    """A readable image path inside the workspace or the skills folder.

    Raises :class:`VisionError` for a path that escapes both roots — the same rule the
    file tools apply, so ``view_image`` cannot be used to read ``~/.ssh``.
    """
    text = (raw or "").strip()
    if not text:
        raise VisionError("view_image needs a path or an http(s) URL.")
    roots = _roots(workspace)
    tried: list[Path] = []
    for root in roots:
        candidate = Path(text) if Path(text).is_absolute() else root / text
        try:
            candidate = candidate.resolve()
        except OSError:  # pragma: no cover - unreadable path
            continue
        if candidate != root and root not in candidate.parents:
            continue
        tried.append(candidate)
        if candidate.is_file():
            return candidate
    if tried:
        raise VisionError(f"no such image: {text}")
    raise VisionError(
        f"path '{text}' is outside the project workspace and the skills folder."
    )


def _media_type(name: str, raw: bytes) -> str:
    for magic, media_type in MAGIC:
        if raw.startswith(magic):
            return media_type
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    suffix = Path(name).suffix.lower()
    if suffix in MEDIA_TYPES:
        return MEDIA_TYPES[suffix]
    raise VisionError(
        f"'{name}' is not a PNG, JPEG, GIF or WebP image (supported: "
        f"{', '.join(sorted(MEDIA_TYPES))})."
    )


def load_file(path: Path) -> LoadedImage:
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise VisionError(f"{path.name} is {size // 1024} KB — the limit is {MAX_IMAGE_BYTES // 1024} KB.")
    raw = path.read_bytes()
    return LoadedImage(
        media_type=_media_type(path.name, raw),
        data=base64.b64encode(raw).decode("ascii"),
        source=str(path),
        size_bytes=len(raw),
    )


async def load_url(url: str) -> LoadedImage:
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        async with client.stream("GET", url, headers={"User-Agent": "GrokPot/0.1"}) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    raise VisionError(
                        f"{url} is larger than {MAX_IMAGE_BYTES // 1024} KB — download it "
                        "and shrink it first."
                    )
            raw = b"".join(chunks)
            header = str(response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if not raw:
        raise VisionError(f"{url} returned an empty body.")
    media_type = header if header in MEDIA_TYPES.values() else _media_type(url, raw)
    return LoadedImage(
        media_type=media_type,
        data=base64.b64encode(raw).decode("ascii"),
        source=url,
        size_bytes=len(raw),
    )


async def load(source: str, workspace: Path | None = None) -> LoadedImage:
    """Load an image from a URL, the workspace, or the skills folder."""
    text = (source or "").strip()
    if text.lower().startswith(("http://", "https://")):
        return await load_url(text)
    path = resolve_path(text, workspace)
    return await asyncio.to_thread(load_file, path)


# --------------------------------------------------------------------------- #
# Model choice
# --------------------------------------------------------------------------- #


def pick_model(agent: dict[str, Any] | None = None) -> str:
    """The ``provider:model`` spec that will look at the image."""
    if agent is not None and registry.is_vision(agent.get("model"), agent):
        return registry.resolved_label(agent.get("model"), agent)
    configured = (config.get_settings().vision_model or "").strip()
    if configured:
        try:
            return registry.resolved_label(configured)
        except ProviderError as exc:
            raise VisionError(f"settings.vision_model is not usable: {exc}") from exc
    available = catalog.vision_specs()
    if available:
        return available[0]
    raise VisionError(
        "no vision-capable model is configured. Add a key for a provider with a vision "
        "model (Claude, GPT-4o/5, Gemini) or set 'vision_model' in Settings."
    )


async def describe(
    source: str,
    question: str = "",
    agent: dict[str, Any] | None = None,
    workspace: Path | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Load ``source`` and ask a vision model about it. Raises :class:`VisionError`."""
    image = await load(source, workspace)
    spec = (model or "").strip() or pick_model(agent)
    asked = (question or "").strip() or DEFAULT_QUESTION
    try:
        # v3.3 §24: the spec may name a provider account; keep it in the reported model.
        provider_name, account, model_id, provider = registry.resolve_full(spec)
    except ProviderError as exc:
        raise VisionError(str(exc)) from exc
    if not catalog.is_vision_model(provider_name, model_id):
        raise VisionError(f"{spec} cannot view images — pick a vision model in Settings.")
    messages = [{"role": "user", "content": [text_part(asked), image.as_part()]}]
    try:
        reply = await provider.chat(model_id, VISION_SYSTEM, messages, [])
    except ProviderError as exc:
        raise VisionError(f"{spec} could not read the image: {exc}") from exc
    answer = (reply.text or "").strip() or "(the model returned no description)"
    return {
        # `text` is what the UI reads (VisionResult); `answer` keeps the tool path honest.
        "text": answer,
        "answer": answer,
        "model": registry.spec_label(provider_name, account, model_id),
        "source": image.source,
        "media_type": image.media_type,
        "size_bytes": image.size_bytes,
        "question": asked,
        "usage": reply.usage,
    }


# --------------------------------------------------------------------------- #
# Tool
# --------------------------------------------------------------------------- #

VIEW_IMAGE_SCHEMA: dict[str, Any] = {
    "name": "view_image",
    "description": (
        "Look at an image and get it described in words. Use it whenever the answer is "
        "inside a picture: a screenshot you or the `browser` tool saved, a chart, a "
        "diagram, a scanned page, a photo, or a logo. Pass a workspace-relative path, "
        "a skill file, or an http(s) URL (PNG/JPEG/GIF/WebP, up to 8 MB). Ask a "
        "specific `question` when you need one detail — 'what error does this dialog "
        "show?' beats a full description. Cheap and read-only, so prefer it over "
        "guessing what a file contains from its name."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path_or_url": {
                "type": "string",
                "description": (
                    "Image to look at: a path relative to the project workspace, a path "
                    "inside the skills folder, or an absolute http(s) URL."
                ),
            },
            "question": {
                "type": "string",
                "description": f"What to ask about the image (default: '{DEFAULT_QUESTION}').",
            },
        },
        "required": ["path_or_url"],
    },
}


async def view_image_tool(ctx: Any, args: dict[str, Any]) -> str:
    source = str(args.get("path_or_url") or args.get("path") or args.get("url") or "").strip()
    if not source:
        return "[error] view_image needs a path or an http(s) URL."
    try:
        result = await describe(
            source,
            question=str(args.get("question") or ""),
            agent=getattr(ctx, "agent", None),
            workspace=ctx.workspace() if hasattr(ctx, "workspace") else None,
        )
    except VisionError as exc:
        return f"[error] view_image: {exc}"
    except Exception as exc:  # noqa: BLE001 - a bad image must not kill the agent loop
        log.warning("view_image failed for %s: %s", source, exc)
        return f"[error] view_image: {exc}"
    return f"Image: {result['source']} ({result['media_type']}, via {result['model']})\n\n{result['answer']}"


toolkit.register(VIEW_IMAGE_SCHEMA, view_image_tool, kinds=toolkit.ALL_KINDS, safe=True, tags=("vision",))
