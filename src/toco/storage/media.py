"""Content-addressed lossless media storage, MCP image encoding, and keyframe collage builder."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont, features

from toco.core.types import TocoValidationError


def _load_label_font(size: int) -> ImageFont.ImageFont:
    for path in (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


class FrameCache:
    """Short-lived thread-safe in-memory recent-frame cache to eliminate redundant back-to-back screencaps."""

    def __init__(self, ttl_ms: int = 1500):
        self.ttl_ms = max(0, int(ttl_ms))
        self._lock = threading.Lock()
        self._ts: float = 0.0
        self._image: Image.Image | None = None
        self._snapshot: Any | None = None

    def put(self, image: Image.Image, snapshot: Any) -> None:
        with self._lock:
            self._ts = time.monotonic()
            self._image = image
            self._snapshot = snapshot

    def get_if_fresh_with_ts(
        self, *, max_age_ms: int | None = None
    ) -> tuple[Image.Image, Any, float] | None:
        """Atomically return `(image, snapshot, cached_monotonic_ts)` if within TTL."""
        limit = self.ttl_ms if max_age_ms is None else max(0, int(max_age_ms))
        if limit <= 0:
            return None
        with self._lock:
            if self._image is None or self._snapshot is None:
                return None
            if (time.monotonic() - self._ts) * 1000.0 <= float(limit):
                return self._image, self._snapshot, float(self._ts)
            return None

    def get_if_fresh(self, *, max_age_ms: int | None = None) -> tuple[Image.Image, Any] | None:
        res = self.get_if_fresh_with_ts(max_age_ms=max_age_ms)
        if res is None:
            return None
        return res[0], res[1]

    def invalidate(self) -> None:
        with self._lock:
            self._ts = 0.0
            self._image = None
            self._snapshot = None


class MediaStore:
    """SHA256-deduplicated PNG store for raw screenshots, zoomed crops, and debug overlays."""

    def __init__(self, media_dir: Path):
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._crop_lock = threading.Lock()
        self._crop_registry: dict[str, dict[str, Any]] = {}

    def _crop_meta_path(self, crop_id: str) -> Path:
        if "/" in crop_id or "\\" in crop_id or ".." in crop_id:
            raise TocoValidationError(f"Invalid coord_frame: {crop_id!r}")
        return self.media_dir / f"{crop_id}.crop.json"

    def _load_crop_meta_unlocked(self, crop_id: str) -> dict[str, Any] | None:
        m = self._crop_registry.get(crop_id)
        if m is not None:
            return dict(m)
        try:
            sidecar = self._crop_meta_path(crop_id)
        except TocoValidationError:
            return None
        if not sidecar.is_file():
            return None
        try:
            parsed = json.loads(sidecar.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("full_box_norm"), list) and len(parsed["full_box_norm"]) == 4:
                rs = parsed.get("root_size")
                if isinstance(rs, list) and len(rs) == 2:
                    parsed["root_size"] = (int(rs[0]), int(rs[1]))
                self._crop_registry[crop_id] = parsed
                return dict(parsed)
        except Exception:
            return None
        return None

    def _persist_crop_meta(self, crop_id: str, meta: dict[str, Any]) -> None:
        sidecar = self._crop_meta_path(crop_id)
        payload = json.dumps(
            {
                **meta,
                "root_size": [int(meta["root_size"][0]), int(meta["root_size"][1])],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".crop_", suffix=".tmp", dir=str(self.media_dir))
        tmp_path = Path(tmp_name)
        try:
            os.close(fd)
            tmp_path.write_bytes(payload)
            tmp_path.replace(sidecar)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def register_crop(
        self,
        crop_id: str,
        *,
        source_media_id: str,
        box_norm: list[float],
        source_size: tuple[int, int],
    ) -> dict[str, Any]:
        """Register a crop_zoom artifact's exact full-screen [0..1000] bounds (supports chained & cross-process zooms)."""
        if len(box_norm) != 4:
            raise TocoValidationError("box_norm must contain 4 numbers [x0, y0, x1, y1]")
        sx0, sy0, sx1, sy1 = (float(box_norm[0]), float(box_norm[1]), float(box_norm[2]), float(box_norm[3]))
        with self._crop_lock:
            parent = self._load_crop_meta_unlocked(source_media_id)
            if parent is not None:
                px0, py0, px1, py1 = parent["full_box_norm"]
                pw = px1 - px0
                ph = py1 - py0
                full_box = [
                    px0 + (sx0 / 1000.0) * pw,
                    py0 + (sy0 / 1000.0) * ph,
                    px0 + (sx1 / 1000.0) * pw,
                    py0 + (sy1 / 1000.0) * ph,
                ]
                root_size = tuple(parent["root_size"])
                depth = int(parent["depth"]) + 1
            else:
                full_box = [sx0, sy0, sx1, sy1]
                root_size = (int(source_size[0]), int(source_size[1]))
                depth = 1
            meta = {
                "crop_id": crop_id,
                "source_media_id": source_media_id,
                "full_box_norm": full_box,
                "root_size": root_size,
                "depth": depth,
            }
            self._crop_registry[crop_id] = meta
            self._persist_crop_meta(crop_id, meta)
            return dict(meta)

    def get_crop_meta(self, crop_id: str) -> dict[str, Any] | None:
        with self._crop_lock:
            return self._load_crop_meta_unlocked(crop_id)

    def map_crop_point_to_full_norm(
        self,
        crop_id: str,
        x_local: float,
        y_local: float,
        *,
        current_size: tuple[int, int] | None = None,
    ) -> tuple[float, float, dict[str, Any]]:
        """Map a [0..1000] coordinate inside a registered crop_zoom image back to full-screen [0..1000]."""
        meta = self.get_crop_meta(crop_id)
        if meta is None:
            raise TocoValidationError(
                f"Unknown coord_frame {crop_id!r}. Pass a screenshot_id returned by `crop_zoom`."
            )
        if current_size is not None:
            root_w, root_h = meta["root_size"]
            cur_w, cur_h = current_size
            if (root_w > root_h) != (cur_w > cur_h):
                raise TocoValidationError(
                    f"coord_frame {crop_id!r} orientation mismatch: crop was captured in "
                    f"{'landscape' if root_w > root_h else 'portrait'}, but current screen is "
                    f"{'landscape' if cur_w > cur_h else 'portrait'}."
                )
        x0, y0, x1, y1 = meta["full_box_norm"]
        full_x = max(0.0, min(1000.0, x0 + (float(x_local) / 1000.0) * (x1 - x0)))
        full_y = max(0.0, min(1000.0, y0 + (float(y_local) / 1000.0) * (y1 - y0)))
        return full_x, full_y, meta

    def save_image(self, image: Image.Image, *, tag: str = "frame") -> tuple[str, Path, str]:
        """Store lossless PNG deduplicated by SHA256; returns (media_id, path, sha256)."""
        rgb = image.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()
        safe_tag = "".join(ch for ch in tag if ch.isalnum() or ch in ("_", "-"))[:24] or "frame"
        media_id = f"{safe_tag}_{sha[:16]}"
        path = self.media_dir / f"{media_id}.png"
        if not path.exists():
            fd, tmp_name = tempfile.mkstemp(prefix=f".{media_id}_", suffix=".tmp", dir=str(self.media_dir))
            tmp = Path(tmp_name)
            try:
                os.close(fd)
                tmp.write_bytes(raw)
                tmp.replace(path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        return media_id, path, sha

    def get_path(self, media_id: str) -> Path:
        if "/" in media_id or "\\" in media_id or ".." in media_id:
            raise TocoValidationError(f"Invalid media_id: {media_id!r}")
        candidate = self.media_dir / f"{media_id}.png"
        if not candidate.is_file():
            raise TocoValidationError(f"Media artifact not found: {media_id!r}")
        return candidate

    def load_image(self, media_id: str) -> Image.Image:
        path = self.get_path(media_id)
        with Image.open(path) as im:
            return im.convert("RGB")

    def save_video_frames(
        self,
        frames: list[Image.Image],
        *,
        fps: float = 2.0,
        max_edge: int = 720,
        tag: str = "clip",
    ) -> tuple[str, Path, str, dict[str, Any]]:
        """Encode a sequence of PIL frames into a lightweight content-addressed MP4 clip.

        Uses pure in-process OpenCV (`cv2.VideoWriter`, no external subprocess/ffmpeg needed),
        preferring H.264 (`avc1`) when available on the platform and falling back to MPEG-4 (`mp4v`).
        """
        if not frames:
            raise TocoValidationError("Cannot encode video from empty frame list")

        try:
            import cv2  # type: ignore[import-not-found]
            import numpy as np  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TocoValidationError(
                "`opencv-python` and `numpy` are required to encode MP4 video clips."
            ) from exc

        eff_fps = max(1.0, min(30.0, float(fps)))
        src_w, src_h = frames[0].size
        longest = max(1, src_w, src_h)
        scale = min(1.0, float(max_edge) / float(longest)) if max_edge > 0 else 1.0
        # Even width/height (>= 2) required for standard YUV420 MP4 codecs
        vw = max(2, int(round(src_w * scale)) // 2 * 2)
        vh = max(2, int(round(src_h * scale)) // 2 * 2)

        prepared = [
            f.convert("RGB").resize((vw, vh), Image.Resampling.LANCZOS)
            if f.size != (vw, vh) or f.mode != "RGB"
            else f
            for f in frames
        ]

        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".toco_vid_", suffix=".mp4", dir=str(self.media_dir))
        tmp_path = Path(tmp_name)
        try:
            import os

            os.close(tmp_fd)
            encoder = ""
            # Prefer H.264 (avc1) when available on the platform, falling back to universal MPEG-4 (mp4v).
            for fourcc_name in ("avc1", "mp4v"):
                writer = cv2.VideoWriter(
                    str(tmp_path), cv2.VideoWriter_fourcc(*fourcc_name), eff_fps, (vw, vh)
                )
                if not writer.isOpened():
                    writer.release()
                    continue
                try:
                    for im in prepared:
                        arr = np.asarray(im, dtype=np.uint8)[:, :, ::-1]  # RGB -> BGR
                        writer.write(arr)
                finally:
                    writer.release()
                if tmp_path.exists() and tmp_path.stat().st_size > 0:
                    encoder = f"opencv_{fourcc_name}"
                    break
            if not encoder:
                raise TocoValidationError("OpenCV VideoWriter failed to encode MP4 video.")

            raw_bytes = tmp_path.read_bytes()
            sha = hashlib.sha256(raw_bytes).hexdigest()
            safe_tag = "".join(ch for ch in tag if ch.isalnum() or ch in ("_", "-"))[:24] or "clip"
            video_id = f"{safe_tag}_{sha[:16]}"
            final_path = self.media_dir / f"{video_id}.mp4"
            if final_path.exists():
                tmp_path.unlink(missing_ok=True)
            else:
                tmp_path.replace(final_path)

            meta = {
                "width": vw,
                "height": vh,
                "fps": round(eff_fps, 2),
                "frame_count": len(prepared),
                "size_bytes": len(raw_bytes),
                "encoder": encoder,
            }
            return video_id, final_path, sha, meta
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def get_video_path(self, video_id: str) -> Path:
        if "/" in video_id or "\\" in video_id or ".." in video_id:
            raise TocoValidationError(f"Invalid video_id: {video_id!r}")
        candidate = self.media_dir / f"{video_id}.mp4"
        if not candidate.is_file():
            raise TocoValidationError(f"Video artifact not found: {video_id!r}")
        return candidate

    def encode_video_b64(self, video_id: str) -> tuple[str, int]:
        path = self.get_video_path(video_id)
        raw = path.read_bytes()
        return base64.b64encode(raw).decode("ascii"), len(raw)

    def encode_for_mcp(
        self,
        media_id: str,
        *,
        max_edge: int = 1600,
        fmt: Literal["webp", "jpeg", "png"] = "png",
        jpeg_quality: int = 92,
        max_bytes: int = 0,
    ) -> tuple[str, str]:
        """Encode a stored media image into (base64_str, mime_type) suitable for MCP ImageContent.

        When `max_bytes > 0` (e.g. `9600` to stay safely under host 10 KB inline cutoff), adaptively
        searches `(edge, quality)` to preserve maximum text legibility within the byte budget while
        keeping the full lossless PNG untouched on disk for the Decision model and `crop_zoom`.
        """
        im = self.load_image(media_id)
        eff_fmt: Literal["webp", "jpeg", "png"] = fmt
        if eff_fmt == "webp" and not features.check("webp"):
            eff_fmt = "jpeg"

        def _resize(src: Image.Image, limit: int) -> Image.Image:
            w, h = src.size
            longest = max(w, h)
            if limit > 0 and longest > limit:
                scale = limit / float(longest)
                return src.resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.Resampling.LANCZOS,
                )
            return src

        def _encode_bytes(img: Image.Image, quality: int, fmt_override: str | None = None) -> tuple[bytes, str]:
            buf = io.BytesIO()
            f = fmt_override or eff_fmt
            if f == "png":
                img.save(buf, format="PNG")
                return buf.getvalue(), "image/png"
            if f == "webp":
                img.save(buf, format="WEBP", quality=quality, method=4)
                return buf.getvalue(), "image/webp"
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"

        base_img = _resize(im, max_edge)
        raw, mime = _encode_bytes(base_img, jpeg_quality)
        if max_bytes <= 0 or len(raw) <= max_bytes:
            return base64.b64encode(raw).decode("ascii"), mime
        if eff_fmt == "png":
            eff_fmt = "webp" if features.check("webp") else "jpeg"
            raw, mime = _encode_bytes(base_img, jpeg_quality)
            if len(raw) <= max_bytes:
                return base64.b64encode(raw).decode("ascii"), mime

        # Adaptive text-first ladder: prefer higher resolution before dropping quality too low
        longest_src = max(base_img.size)
        edge_ladder: list[int] = []
        for e in (960, 800, 720, 640, 560, 480, 420, 360, 300, 240):
            cand = min(longest_src, e)
            if not edge_ladder or cand < edge_ladder[-1]:
                edge_ladder.append(cand)
        qualities = (72, 58, 46, 36, 28, 22) if eff_fmt == "webp" else (72, 56, 42, 30, 22)

        best_raw = raw
        for edge in edge_ladder:
            resized = _resize(base_img, edge)
            # Quick check lowest quality at this edge; skip straight to smaller edge if still over budget
            low_raw, _ = _encode_bytes(resized, qualities[-1])
            if len(low_raw) > max_bytes:
                best_raw = low_raw
                continue
            # Fits at this resolution — pick highest quality within budget!
            best_for_edge = low_raw
            for q in qualities[:-1]:
                cand_raw, _ = _encode_bytes(resized, q)
                if len(cand_raw) <= max_bytes:
                    best_for_edge = cand_raw
                    break
            return base64.b64encode(best_for_edge).decode("ascii"), mime

        return base64.b64encode(best_raw).decode("ascii"), mime


def build_keyframe_collage(
    frames: list[tuple[Image.Image, str]],
    *,
    cols: int = 3,
    tile_width: int = 480,
    header_height: int = 40,
    padding: int = 14,
) -> Image.Image:
    """Stitch multiple keyframe screenshots into one labeled grid image for L2 -> L3 summaries."""
    if not frames:
        raise TocoValidationError("Cannot build collage from empty frame list")

    cols = max(1, min(cols, len(frames)))
    rows = math.ceil(len(frames) / cols)

    # Preserve aspect ratio using first frame as tile height reference
    ref_w, ref_h = frames[0][0].size
    tile_height = max(120, round(tile_width * (ref_h / max(1, ref_w))))
    eff_header = max(0, int(header_height))
    cell_w = tile_width
    cell_h = tile_height + eff_header

    canvas_w = padding + cols * (cell_w + padding)
    canvas_h = padding + rows * (cell_h + padding)
    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 22, 28))
    draw = ImageDraw.Draw(canvas)
    font = _load_label_font(22) if eff_header > 0 else None

    for idx, (img, label) in enumerate(frames):
        r, c = divmod(idx, cols)
        x0 = padding + c * (cell_w + padding)
        y0 = padding + r * (cell_h + padding)
        if eff_header > 0 and font is not None:
            draw.rectangle((x0, y0, x0 + cell_w, y0 + eff_header), fill=(30, 41, 59))
            short_label = (label or f"Step {idx + 1}")[:36]
            draw.text((x0 + 8, y0 + eff_header / 2), short_label, font=font, fill=(241, 245, 249), anchor="lm")

        resized = img.convert("RGB").resize((tile_width, tile_height), Image.Resampling.LANCZOS)
        canvas.paste(resized, (x0, y0 + eff_header))
        draw.rectangle((x0, y0, x0 + cell_w, y0 + cell_h), outline=(71, 85, 105), width=2)

    return canvas
