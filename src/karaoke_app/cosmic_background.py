"""Deterministic cosmic dust backgrounds shared by local previews and Colab renders."""

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

LOGGER = logging.getLogger(__name__)


def normalize_cosmic_background(value: dict[str, Any]) -> dict[str, Any]:
    """Validate the complete cosmic background section, filling reproducible defaults."""
    defaults = {
        "kind": "cosmic", "color": "#BC737D", "secondary_color": "#E5A28E", "base_color": "#08090C",
        "overlay_opacity": 0.0, "opacity": 0.85, "speed": 0.35, "turbulence": 0.8,
        "density": 0.55, "detail": 0.65, "brightness": 1.0, "contrast": 1.4,
        "scale": 3.0, "seed": 7, "loop_seconds": 20.0, "appearance": "cosmic",
    }
    unknown = set(value) - defaults.keys()
    if unknown:
        raise ValueError(f"background: unknown keys: {', '.join(sorted(unknown))}")
    result = defaults | value
    if result["kind"] != "cosmic":
        raise ValueError("background.kind must be cosmic")
    for key in ("color", "secondary_color", "base_color"):
        color = result[key]
        if not isinstance(color, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise ValueError(f"background.{key} must be an RGB hex color")
        result[key] = f"#{color.lstrip('#').upper()}"
    if result["appearance"] not in ("cosmic", "fluid"):
        raise ValueError("background.appearance must be cosmic or fluid")
    ranges = {
        "overlay_opacity": (0, 1), "opacity": (0, 1), "speed": (0, 3), "turbulence": (0, 2),
        "density": (0, 1), "detail": (0, 1), "brightness": (0, 3), "contrast": (0.2, 3),
        "scale": (1, 8), "loop_seconds": (2, 120),
    }
    for key, (low, high) in ranges.items():
        number = result[key]
        if type(number) not in (int, float) or not math.isfinite(number) or not low <= number <= high:
            raise ValueError(f"background.{key} must be between {low} and {high}")
    if type(result["seed"]) is not int or not 0 <= result["seed"] <= 2**32 - 1:
        raise ValueError("background.seed must be an integer between 0 and 4294967295")
    return result


def _noise(x: np.ndarray, y: np.ndarray, seed: int) -> np.ndarray:
    ix, iy = np.floor(x), np.floor(y)
    fx, fy = x - ix, y - iy
    fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    ix, iy = ix.astype(np.int64).astype(np.uint32), iy.astype(np.int64).astype(np.uint32)

    def corner(dx: int, dy: int) -> np.ndarray:
        n = (ix + dx) * np.uint32(374761393) + (iy + dy) * np.uint32(668265263) + np.uint32(seed % 2**32)
        n = (n ^ (n >> 13)) * np.uint32(1274126177)
        return (n ^ (n >> 16)).astype(np.float64) / 4294967295

    return (corner(0, 0) * (1 - fx) + corner(1, 0) * fx) * (1 - fy) + (
        corner(0, 1) * (1 - fx) + corner(1, 1) * fx
    ) * fy


def _cloud_noise(x: np.ndarray, y: np.ndarray, seed: int, octaves: int = 5) -> np.ndarray:
    result = np.zeros_like(x)
    for octave in range(octaves):
        frequency = 2**octave
        result += _noise(x * frequency, y * frequency, seed + octave * 41) * 0.5 ** (octave + 1)
    return result / (1 - 0.5**octaves)


class CosmicBackground:
    """Render translucent flowing veils with multiscale granular dust."""

    def __init__(self, background: dict[str, Any], width: int, height: int):
        self.config = normalize_cosmic_background(background)
        if type(width) is not int or type(height) is not int or width < 2 or height < 2:
            raise ValueError("Background dimensions must be integers of at least 2 pixels")
        self.size = (width, height)
        # A fixed field resolution keeps motion consistent across preview/output sizes.
        field_width = 240 if self.config["appearance"] == "fluid" else 480
        field_height = max(2, round(field_width * height / width))
        self.y, self.x = np.mgrid[0:field_height, 0:field_width].astype(np.float64)
        self.x = (self.x / field_width - 0.5) * width / height * self.config["scale"]
        self.y = (self.y / field_height - 0.5) * self.config["scale"]
        if self.config["appearance"] == "fluid":
            return
        self.grain_margin = math.ceil(self.config["speed"] * 24) + 2
        rng = np.random.default_rng(self.config["seed"])
        grain_size = (height + 2 * self.grain_margin, width + 2 * self.grain_margin)
        # A skewed distribution gives fine dust bright flecks and dark gaps, instead of uniform TV noise.
        fine = rng.random(grain_size).astype(np.float32) ** 5
        coarse = Image.fromarray((rng.random((max(2, height // 3), max(2, width // 3))) * 255).astype(np.uint8))
        coarse = coarse.resize((grain_size[1], grain_size[0]), Image.Resampling.BILINEAR)
        grain = np.clip(fine * 0.75 + np.array(coarse, dtype=np.float32) / 255 * 0.25, 0, 1)
        self.grain = Image.fromarray((grain * 255).astype(np.uint8))
        self.grain.load()  # Frames may be drawn from several threads; never load lazily inside one.
        self.dust_lut = self._dust_lut()

    def _rgb(self, key: str) -> np.ndarray:
        color = self.config[key].lstrip("#")
        return np.array([int(color[i:i + 2], 16) for i in (0, 2, 4)])

    def _dust_lut(self) -> np.ndarray:
        """Tabulate the dust shading for every (veil, grain) byte pair with the per-pixel formula.

        Each output channel depends only on that channel's veil byte and the grain byte, so
        evaluating the same float operations on all 256 x 256 pairs gives identical bytes at a
        fraction of the full-frame cost. Indexed as ``lut[channel, veil << 8 | grain]``.
        """
        cfg = self.config
        pixels = np.repeat(np.arange(256, dtype=np.float32)[:, None, None], 256, axis=1).repeat(3, axis=2)
        dust = (np.arange(256, dtype=np.float32) / 255)[None, :, None]
        emission = pixels - self._rgb("base_color")
        pixels += emission * cfg["detail"] * (dust - 0.25) * 1.8
        pixels += self._rgb("color") * cfg["opacity"] * cfg["brightness"] * cfg["detail"] * dust**2 * 0.22
        pixels *= 1 - cfg["overlay_opacity"]
        table = np.clip(pixels, 0, 255).astype(np.uint8)
        return np.ascontiguousarray(table.reshape(256 * 256, 3).T)

    def frame(self, seconds: float) -> Image.Image:
        """Return an RGB frame; motion closes seamlessly after loop_seconds."""
        cfg = self.config
        angle = 2 * math.pi * (seconds % cfg["loop_seconds"]) / cfg["loop_seconds"]
        radius = cfg["speed"] * cfg["loop_seconds"] / (2 * math.pi) * 0.13
        x = self.x + radius * math.sin(angle)
        y = self.y + radius * (math.cos(angle) - 1)
        seed = cfg["seed"]
        flow_x = radius * (math.cos(angle) - 1)
        flow_y = radius * math.sin(angle)
        warp_x = _cloud_noise(x + 4.2 + flow_x, y + 1.7 - flow_y, seed, 3) - 0.5
        warp_y = _cloud_noise(x - 2.3 - flow_y, y + 6.1 + flow_x, seed + 83, 3) - 0.5
        x = x + cfg["turbulence"] * 1.4 * warp_x
        y = y + cfg["turbulence"] * 1.4 * warp_y
        if cfg["appearance"] == "fluid":
            return self._fluid_frame(x, y)
        phase = (seed % 997) * 0.17
        fold = y + 0.65 * np.sin(x * 1.15 + phase) + 0.4 * np.sin(x * 2.1 - y * 0.7)
        haze = _cloud_noise(x * 0.65, y * 0.65, seed + 197, 2)
        width = (0.16 + cfg["density"] * 0.4) * (0.55 + haze)
        ribbon = np.exp(-((fold - 0.55) / width) ** 2)
        upper_fold = y + 0.85 * np.sin(x * 0.85 + phase + 0.9) + 1.1
        ribbon += np.exp(-(upper_fold / (width * 1.4)) ** 2) * 0.65
        glow = np.exp(-((x - 1.8) ** 2 * 0.5 + (y + 1.1) ** 2 * 1.4))
        veil = ribbon * (0.2 + 0.6 * haze) + haze * 0.16 + glow * 0.32
        density = np.clip(veil * (0.5 + cfg["density"]), 0, 1) ** cfg["contrast"]
        light = np.clip(ribbon * haze * 0.7, 0, 1)[..., None]
        tint = self._rgb("color") * (1 - light) + self._rgb("secondary_color") * light
        alpha = (density * cfg["opacity"])[..., None]
        pixels = (self._rgb("base_color") * (1 - alpha) + tint * alpha * cfg["brightness"])
        smooth = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(2))
        smooth = smooth.resize(self.size, Image.Resampling.LANCZOS)
        shift = cfg["speed"] * 24
        grain = self.grain.transform(
            self.size, Image.Transform.AFFINE,
            (1, 0, self.grain_margin + shift * math.sin(angle),
             0, 1, self.grain_margin + shift * math.cos(angle)),
            Image.Resampling.BILINEAR,
        )
        # Dust also catches a little light in the dark gaps, as in the reference's granular veil.
        veil = np.asarray(smooth)
        dust = np.asarray(grain, dtype=np.uint16)
        shaded = np.empty_like(veil)
        for channel in range(3):
            # Every index is below 65536, so "clip" only skips numpy's bounds-check buffering.
            np.take(self.dust_lut[channel], veil[..., channel].astype(np.uint16) << 8 | dust,
                    out=shaded[..., channel], mode="clip")
        return Image.fromarray(shaded)

    def _fluid_frame(self, x: np.ndarray, y: np.ndarray) -> Image.Image:
        cfg = self.config
        blend = (np.sin(x * 0.7 + np.sin(y * 0.8)) + 1) / 2
        colors = [np.array([int(cfg[key][i:i + 2], 16) for i in (1, 3, 5)])
                  for key in ("color", "secondary_color")]
        pixels = colors[0] * blend[..., None] + colors[1] * (1 - blend[..., None])
        haze = 0.55 + 0.45 * _cloud_noise(x, y, cfg["seed"], 2)
        pixels *= haze[..., None] * cfg["brightness"] * cfg["opacity"] * (1 - cfg["overlay_opacity"])
        # Bound every channel so bright artwork cannot wash out white sung words.
        pixels = np.clip(pixels, 0, 110)
        frame = Image.fromarray(pixels.astype(np.uint8)).filter(ImageFilter.GaussianBlur(12))
        return frame.resize(self.size, Image.Resampling.BILINEAR)


def _ordered_frames(renderer: CosmicBackground, instants: list[float], workers: int | None = None):
    """Yield RGB frame bytes in order while several frames are drawn at once.

    Frames are independent functions of time and NumPy/Pillow release the GIL for their array
    work, so threads overlap it. A short look-ahead bounds memory to a few frames.
    """
    workers = workers or min(4, os.cpu_count() or 1)
    if workers == 1:
        for seconds in instants:
            yield renderer.frame(seconds).tobytes()
        return
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="background") as executor:
        pending = deque()
        try:
            for seconds in instants:
                pending.append(executor.submit(lambda seconds=seconds: renderer.frame(seconds).tobytes()))
                if len(pending) > workers:
                    yield pending.popleft().result()
            while pending:
                yield pending.popleft().result()
        finally:
            for future in pending:
                future.cancel()


def render_cosmic_video(
    background: dict[str, Any], video: dict[str, int], destination: Path,
    *, duration: float | None = None, start: float = 0, ffmpeg: str | None = None,
) -> Path:
    """Encode the same procedural frames for previews and final-render background loops."""
    renderer = CosmicBackground(background, video["width"], video["height"])
    fps = video["fps"]
    if type(fps) is not int or not 1 <= fps <= 120:
        raise ValueError("Background video fps must be an integer between 1 and 120")
    duration = renderer.config["loop_seconds"] if duration is None else duration
    if not math.isfinite(duration) or duration <= 0 or duration > 120:
        raise ValueError("Background duration must be between 0 (exclusive) and 120 seconds")
    if not math.isfinite(start) or start < 0:
        raise ValueError("Background start must be finite and non-negative")
    if video["width"] % 2 or video["height"] % 2:
        raise ValueError("Background video dimensions must be even for H.264")
    executable = ffmpeg or shutil.which("ffmpeg")
    if executable is None:
        import imageio_ffmpeg

        executable = imageio_ffmpeg.get_ffmpeg_exe()
    destination = destination.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    frame_count = max(1, round(duration * fps))
    LOGGER.debug("Generating cosmic background: %s (%s frames)", destination, frame_count)
    with tempfile.TemporaryDirectory(prefix="cosmic-", dir=destination.parent) as temporary:
        output = Path(temporary) / "background.mp4"
        command = [
            executable, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{video['width']}x{video['height']}", "-r", str(fps), "-i", "pipe:0",
            "-an", "-c:v", "libx264", "-preset", "fast", "-tune", "grain", "-crf", "16", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(output),
        ]
        # Exactly one temporal period even when duration * fps is fractional.
        instants = [start + frame * duration / frame_count for frame in range(frame_count)]
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=errors)
            try:
                last_progress = time.perf_counter()
                with closing(_ordered_frames(renderer, instants)) as frames:
                    for frame, pixels in enumerate(frames):
                        process.stdin.write(pixels)
                        now = time.perf_counter()
                        if frame == 0 or now - last_progress >= .5 or frame + 1 == frame_count:
                            last_progress = now
                            LOGGER.info("Background progress", extra={"user_event": {"kind": "stage",
                                "id": "background_frames", "parent": "background",
                                "label": "Drawing background frames", "completed": frame + 1, "total": frame_count,
                                "detail": f"{frame + 1:,}/{frame_count:,} frames",
                                "state": "done" if frame + 1 == frame_count else "running"}})
                process.stdin.close()
                if process.wait() != 0:
                    errors.seek(0)
                    raise RuntimeError(f"Background encoding failed: {errors.read().decode(errors='replace')}")
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
                raise
        output.replace(destination)
    return destination
