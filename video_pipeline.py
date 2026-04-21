from __future__ import annotations

import random
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from uuid import uuid4

import cv2
import imageio_ffmpeg
import numpy as np
from moviepy import AudioFileClip, CompositeAudioClip, CompositeVideoClip, VideoFileClip
from moviepy.video.fx import Loop
from PIL import Image, ImageFile
from proglog import ProgressBarLogger

from image_download import generate_images_from_audio_duration
from video_selector import get_video_resolution

FPS = 30
SECONDS_PER_IMAGE = 3
TRANSITION_FRAMES = 20
BG_MUSIC_VOLUME = 0.10
OVERLAY_OPACITY = 0.5
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg"}
ImageFile.LOAD_TRUNCATED_IMAGES = True


ProgressCallback = Callable[[int, str], None]


@dataclass(slots=True)
class ProjectPaths:
    source_dir: Path
    data_dir: Path

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def temp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def sfx_dir(self) -> Path:
        return self.source_dir / "sfx"

    @property
    def bg_music_dir(self) -> Path:
        return self.source_dir / "bg_music"

    @property
    def overlay_dir(self) -> Path:
        return self.source_dir / "overlay"


@dataclass(slots=True)
class RenderRequest:
    audio_path: Path
    orientation: str
    image_mode: str
    manual_images: list[Path]
    keywords: list[str]


class MoviePyProgressLogger(ProgressBarLogger):
    def __init__(self, progress_callback: ProgressCallback | None):
        super().__init__()
        self.progress_callback = progress_callback

    def bars_callback(self, bar, attr, value, old_value=None):
        if self.progress_callback is None or attr != "index":
            return

        bar_data = self.bars.get(bar) or {}
        total = bar_data.get("total")
        if not total:
            return

        progress = min(1.0, max(0.0, value / total))

        if bar == "chunk":
            self.progress_callback(92 + int(progress * 3), "Mixing audio")
        elif bar == "frame_index":
            self.progress_callback(95 + int(progress * 5), "Finalizing video")


def resolve_ffmpeg_binary() -> str:
    return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


def ensure_runtime_requirements() -> None:
    ffmpeg_binary = resolve_ffmpeg_binary()
    if not ffmpeg_binary:
        raise RuntimeError("FFmpeg runtime is unavailable. Install FFmpeg or ensure imageio-ffmpeg is installed.")


def ensure_project_dirs(paths: ProjectPaths) -> None:
    for folder in [paths.exports_dir, paths.images_dir, paths.uploads_dir, paths.temp_dir]:
        folder.mkdir(parents=True, exist_ok=True)


def list_audio_files(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    return sorted(path for path in folder.iterdir() if path.suffix.lower() in ALLOWED_AUDIO_EXTENSIONS)


def list_overlay_files(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    return sorted(path for path in folder.iterdir() if path.suffix.lower() == ".mp4")


def validate_images(image_paths: list[Path]) -> list[Path]:
    valid_images: list[Path] = []

    for path in image_paths:
        try:
            with Image.open(path) as image:
                image.verify()
            valid_images.append(path)
        except Exception:
            continue

    if not valid_images:
        raise RuntimeError("No valid images were found.")

    return valid_images


def load_image_rgb(path: Path) -> np.ndarray:
    try:
        with Image.open(path) as image:
            return np.array(image.convert("RGB"))
    except Exception as exc:
        raise RuntimeError(f"Could not load image '{path.name}': {exc}") from exc


def normalize_audio_for_moviepy(audio_path: Path, temp_dir: Path) -> Path:
    temp_dir.mkdir(parents=True, exist_ok=True)
    normalized_path = temp_dir / f"{audio_path.stem}_normalized.wav"

    command = [
        resolve_ffmpeg_binary(),
        "-y",
        "-i",
        str(audio_path),
        "-ar",
        "44100",
        "-ac",
        "2",
        "-vn",
        str(normalized_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Audio normalization failed: {result.stderr.strip()}")
    if not normalized_path.exists() or normalized_path.stat().st_size < 4096:
        raise RuntimeError("Normalized audio file looks invalid.")
    return normalized_path


def load_and_resize(path: Path, width: int, height: int) -> np.ndarray | None:
    image_rgb = load_image_rgb(path)
    image = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR)

    source_height, source_width = image.shape[:2]
    background = cv2.resize(image, (width, height))
    background = cv2.GaussianBlur(background, (51, 51), 0)

    scale = min(width / source_width, height / source_height)
    new_width = int(source_width * scale)
    new_height = int(source_height * scale)

    resized = cv2.resize(image, (new_width, new_height))
    x_offset = (width - new_width) // 2
    y_offset = (height - new_height) // 2
    background[y_offset:y_offset + new_height, x_offset:x_offset + new_width] = resized
    return background


def crop_to_frame(frame: np.ndarray, width: int, height: int) -> np.ndarray:
    frame_height, frame_width = frame.shape[:2]
    if frame_height == height and frame_width == width:
        return frame

    x_offset = max(0, (frame_width - width) // 2)
    y_offset = max(0, (frame_height - height) // 2)
    cropped = frame[y_offset:y_offset + height, x_offset:x_offset + width]
    return cv2.resize(cropped, (width, height))


def safe_write(writer, frame: np.ndarray | None, width: int, height: int) -> bool:
    if frame is None or not isinstance(frame, np.ndarray):
        return False

    if frame.shape[0] != height or frame.shape[1] != width:
        frame = cv2.resize(frame, (width, height))
    if frame.dtype != np.uint8:
        frame = frame.astype(np.uint8)

    writer.send(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    return True


def open_video_writer(temp_video: Path, width: int, height: int):
    writer = imageio_ffmpeg.write_frames(
        str(temp_video),
        (width, height),
        fps=FPS,
        codec="libx264",
        pix_fmt_in="rgb24",
        pix_fmt_out="yuv420p",
        output_params=["-preset", "ultrafast", "-movflags", "+faststart"],
    )
    writer.send(None)
    return writer


def close_video_writer(writer) -> None:
    try:
        writer.close()
    except Exception:
        pass


def zoom_animation(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    image_height, image_width = image.shape[:2]
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        scale = 1 + (index / total) * 0.10
        scaled = cv2.resize(image, (int(image_width * scale), int(image_height * scale)))
        frames.append(crop_to_frame(scaled, width, height))
    return frames


def zoom_out(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    image_height, image_width = image.shape[:2]
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        scale = 1.10 - (index / total) * 0.10
        scaled = cv2.resize(image, (int(image_width * scale), int(image_height * scale)))
        frames.append(crop_to_frame(scaled, width, height))
    return frames


def pan_left_to_right(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    scaled = cv2.resize(image, (width + 180, height))
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        max_shift = scaled.shape[1] - width
        shift = int((index / total) * max_shift)
        frames.append(scaled[:, shift:shift + width])
    return frames


def pan_right_to_left(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    scaled = cv2.resize(image, (width + 180, height))
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        max_shift = scaled.shape[1] - width
        shift = int((1 - (index / total)) * max_shift)
        frames.append(scaled[:, shift:shift + width])
    return frames


def cinematic_pan(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    scaled = cv2.resize(image, (width + 200, height + 120))
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        progress = index / total
        x_shift = int(progress * (scaled.shape[1] - width))
        y_shift = int(progress * (scaled.shape[0] - height))
        frames.append(scaled[y_shift:y_shift + height, x_shift:x_shift + width])
    return frames


def diagonal_drift(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    scaled = cv2.resize(image, (width + 140, height + 140))
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        progress = index / total
        x_shift = int(progress * (scaled.shape[1] - width))
        y_shift = int(progress * (scaled.shape[0] - height))
        frames.append(scaled[y_shift:y_shift + height, x_shift:x_shift + width])
    return frames


def tilt_motion(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    frames = []
    center = (width // 2, height // 2)
    total = FPS * SECONDS_PER_IMAGE
    for index in range(total):
        angle = -2 + (index / total) * 4
        matrix = cv2.getRotationMatrix2D(center, angle, 1.02)
        rotated = cv2.warpAffine(image, matrix, (width, height), borderMode=cv2.BORDER_REFLECT)
        frames.append(rotated)
    return frames


def cinematic_zoom(image: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    return zoom_animation(image, width, height)


def fade_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    return [
        cv2.addWeighted(image_a, 1 - (index / TRANSITION_FRAMES), image_b, index / TRANSITION_FRAMES, 0)
        for index in range(TRANSITION_FRAMES)
    ]


def slide_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    width = image_a.shape[1]
    for index in range(TRANSITION_FRAMES):
        shift = int((index / TRANSITION_FRAMES) * width)
        frame = np.zeros_like(image_a)
        frame[:, :width - shift] = image_a[:, shift:]
        frame[:, width - shift:] = image_b[:, :shift]
        frames.append(frame)
    return frames


def blur_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    for index in range(TRANSITION_FRAMES):
        alpha = index / TRANSITION_FRAMES
        blur_strength = max(1, int(alpha * 31) | 1)
        blurred_a = cv2.GaussianBlur(image_a, (blur_strength, blur_strength), 0)
        blurred_b = cv2.GaussianBlur(image_b, (blur_strength, blur_strength), 0)
        frames.append(cv2.addWeighted(blurred_a, 1 - alpha, blurred_b, alpha, 0))
    return frames


def zoom_blur_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    height, width = image_a.shape[:2]
    for index in range(TRANSITION_FRAMES):
        alpha = index / TRANSITION_FRAMES
        scale_a = 1 + alpha * 0.2
        scale_b = 1.2 - alpha * 0.2
        scaled_a = cv2.resize(image_a, (int(width * scale_a), int(height * scale_a)))
        scaled_b = cv2.resize(image_b, (int(width * scale_b), int(height * scale_b)))
        frame_a = crop_to_frame(scaled_a, width, height)
        frame_b = crop_to_frame(scaled_b, width, height)
        frames.append(cv2.addWeighted(frame_a, 1 - alpha, frame_b, alpha, 0))
    return frames


def whip_pan_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    width = image_a.shape[1]
    for index in range(TRANSITION_FRAMES):
        shift = min(width, int((index / TRANSITION_FRAMES) * width * 1.5))
        frame = np.zeros_like(image_a)
        if shift < width:
            frame[:, :width - shift] = image_a[:, shift:]
            frame[:, width - shift:] = image_b[:, :shift]
        else:
            frame = image_b.copy()
        frames.append(cv2.GaussianBlur(frame, (9, 9), 0))
    return frames


def circle_reveal_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    height, width = image_a.shape[:2]
    center = (width // 2, height // 2)
    max_radius = int(np.hypot(width, height))
    for index in range(TRANSITION_FRAMES):
        radius = int((index / TRANSITION_FRAMES) * max_radius)
        mask = np.zeros((height, width), dtype=np.uint8)
        cv2.circle(mask, center, radius, 255, -1)
        mask_3d = cv2.merge([mask, mask, mask]) / 255.0
        frame = (image_b * mask_3d + image_a * (1 - mask_3d)).astype(np.uint8)
        frames.append(frame)
    return frames


def flash_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    white = np.full_like(image_a, 255)
    midpoint = TRANSITION_FRAMES / 2
    for index in range(TRANSITION_FRAMES):
        if index <= midpoint:
            alpha = index / midpoint
            frame = cv2.addWeighted(image_a, 1 - alpha, white, alpha, 0)
        else:
            alpha = (index - midpoint) / midpoint
            frame = cv2.addWeighted(white, 1 - alpha, image_b, alpha, 0)
        frames.append(frame)
    return frames


def glitch_transition(image_a: np.ndarray, image_b: np.ndarray) -> list[np.ndarray]:
    frames = []
    height = image_a.shape[0]
    for index in range(TRANSITION_FRAMES):
        alpha = index / TRANSITION_FRAMES
        base = cv2.addWeighted(image_a, 1 - alpha, image_b, alpha, 0)
        glitch = base.copy()
        slice_height = max(4, height // 18)
        for _ in range(10):
            y = random.randint(0, max(0, height - slice_height))
            shift = random.randint(-20, 20)
            glitch[y:y + slice_height] = np.roll(glitch[y:y + slice_height], shift, axis=1)
        frames.append(glitch)
    return frames


def choose_animation():
    return random.choice([
        cinematic_zoom,
        zoom_out,
        pan_left_to_right,
        pan_right_to_left,
        cinematic_pan,
        diagonal_drift,
        tilt_motion,
    ])


def choose_transition():
    return random.choice([
        fade_transition,
        slide_transition,
        blur_transition,
        whip_pan_transition,
        zoom_blur_transition,
        circle_reveal_transition,
        flash_transition,
        glitch_transition,
    ])


def get_random_bg_music(bg_music_dir: Path) -> Path | None:
    tracks = list_audio_files(bg_music_dir)
    return random.choice(tracks) if tracks else None


def get_overlay_clip(overlay_dir: Path) -> VideoFileClip | None:
    overlay_files = list_overlay_files(overlay_dir)
    if not overlay_files:
        return None
    return VideoFileClip(str(overlay_files[0]))


def apply_overlay(base_clip, overlay_clip):
    if overlay_clip is None:
        return base_clip

    overlay = overlay_clip.resized(base_clip.size).with_opacity(OVERLAY_OPACITY)
    if overlay.duration < base_clip.duration:
        overlay = overlay.with_effects([Loop(duration=base_clip.duration)])
    else:
        overlay = overlay.subclipped(0, base_clip.duration)
    return CompositeVideoClip([base_clip, overlay])


def create_export_name(exports_dir: Path) -> Path:
    return exports_dir / f"video-{uuid4().hex[:12]}.mp4"


def emit_progress(progress_callback: ProgressCallback | None, value: int, message: str) -> None:
    if progress_callback is not None:
        progress_callback(max(0, min(100, value)), message)


def prepare_images(
    request: RenderRequest,
    paths: ProjectPaths,
    normalized_audio: Path,
    progress_callback: ProgressCallback | None,
) -> list[Path]:
    if request.image_mode == "auto":
        emit_progress(progress_callback, 8, "Downloading images")
        audio_clip = AudioFileClip(str(normalized_audio))
        try:
            return generate_images_from_audio_duration(audio_clip, request.keywords, paths.images_dir)
        finally:
            audio_clip.close()

    emit_progress(progress_callback, 8, "Validating uploaded images")
    return validate_images(request.manual_images)


def add_audio_and_overlay(
    temp_video: Path,
    output_video: Path,
    normalized_audio: Path,
    sfx_times: list[float],
    paths: ProjectPaths,
    progress_callback: ProgressCallback | None,
) -> None:
    voice = None
    video_clip = None
    overlay_clip = None
    final_video = None
    audio_tracks = []

    try:
        emit_progress(progress_callback, 90, "Preparing audio layers")
        voice = AudioFileClip(str(normalized_audio))
        if voice.duration is None or voice.duration <= 0:
            raise RuntimeError("Voice-over audio is empty or corrupted.")

        voice = voice.subclipped(0, max(0.1, voice.duration))
        video_clip = VideoFileClip(str(temp_video))
        audio_tracks = [voice]

        bg_music_path = get_random_bg_music(paths.bg_music_dir)
        if bg_music_path:
            try:
                bg_music = AudioFileClip(str(bg_music_path)).with_volume_scaled(BG_MUSIC_VOLUME)
                loops = int(voice.duration // bg_music.duration) + 1
                music_layers = [bg_music.with_start(index * bg_music.duration) for index in range(loops)]
                audio_tracks.append(CompositeAudioClip(music_layers).subclipped(0, voice.duration))
            except Exception:
                pass

        sfx_files = list_audio_files(paths.sfx_dir)
        for start_time in sfx_times:
            if not sfx_files:
                break
            try:
                audio_tracks.append(AudioFileClip(str(random.choice(sfx_files))).with_start(start_time))
            except Exception:
                continue

        valid_tracks = [track for track in audio_tracks if getattr(track, "duration", 0)]
        if not valid_tracks:
            raise RuntimeError("No audio tracks were available for the export.")

        final_audio = CompositeAudioClip(valid_tracks)
        final_video = video_clip.with_audio(final_audio)
        overlay_clip = get_overlay_clip(paths.overlay_dir)
        final_video = apply_overlay(final_video, overlay_clip)
        final_video.write_videofile(
            str(output_video),
            codec="libx264",
            audio_codec="aac",
            preset="ultrafast",
            logger=MoviePyProgressLogger(progress_callback),
        )
        emit_progress(progress_callback, 100, "Video is ready")
    finally:
        for track in audio_tracks:
            try:
                track.close()
            except Exception:
                pass
        if overlay_clip is not None:
            overlay_clip.close()
        if final_video is not None:
            final_video.close()
        if video_clip is not None:
            video_clip.close()
        if voice is not None:
            voice.close()
        if temp_video.exists():
            temp_video.unlink()


def render_video(
    request: RenderRequest,
    paths: ProjectPaths,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    ensure_runtime_requirements()
    ensure_project_dirs(paths)

    emit_progress(progress_callback, 2, "Preparing render")
    width, height = get_video_resolution(request.orientation)
    normalized_audio = normalize_audio_for_moviepy(
        request.audio_path,
        paths.temp_dir / f"audio_{uuid4().hex}",
    )

    voice_clip = AudioFileClip(str(normalized_audio))
    try:
        voice_duration = voice_clip.duration
    finally:
        voice_clip.close()

    image_paths = prepare_images(request, paths, normalized_audio, progress_callback)
    total_frames_needed = max(1, int(voice_duration * FPS))

    temp_video = paths.temp_dir / f"render_{uuid4().hex}.mp4"
    final_output = create_export_name(paths.exports_dir)
    writer = open_video_writer(temp_video, width, height)

    frame_count = 0
    image_index = 0
    previous_image = None
    sfx_times: list[float] = []
    last_percent = -1

    try:
        emit_progress(progress_callback, 10, "Rendering video frames")
        while frame_count < total_frames_needed:
            image_path = image_paths[image_index % len(image_paths)]
            image = load_and_resize(image_path, width, height)
            image_index += 1
            if image is None:
                continue

            sfx_times.append(frame_count / FPS)

            if previous_image is not None:
                for frame in choose_transition()(previous_image, image):
                    if safe_write(writer, frame, width, height):
                        frame_count += 1
                    current_percent = 10 + int((frame_count / total_frames_needed) * 78)
                    if current_percent > last_percent:
                        emit_progress(progress_callback, current_percent, "Rendering video frames")
                        last_percent = current_percent
                    if frame_count >= total_frames_needed:
                        break

            for frame in choose_animation()(image, width, height):
                if safe_write(writer, frame, width, height):
                    frame_count += 1
                current_percent = 10 + int((frame_count / total_frames_needed) * 78)
                if current_percent > last_percent:
                    emit_progress(progress_callback, current_percent, "Rendering video frames")
                    last_percent = current_percent
                if frame_count >= total_frames_needed:
                    break

            previous_image = image
    finally:
        close_video_writer(writer)

    try:
        add_audio_and_overlay(temp_video, final_output, normalized_audio, sfx_times, paths, progress_callback)
        return final_output
    finally:
        if normalized_audio.exists():
            normalized_audio.unlink()
