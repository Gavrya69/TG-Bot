import logging
import os
import shutil
from enum import Enum

import yt_dlp

from services.cookies import get_cookies_path

logger = logging.getLogger(__name__)

OUTPUT_PATH = "./temp"
MAX_VIDEO_SIZE = 50 * 1024 * 1024  # 50 MB
MAX_AUDIO_SIZE = 50 * 1024 * 1024
AUDIO_BITRATE = "192"  # in kbps

BASE_OPTS = {
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "outtmpl": os.path.join(OUTPUT_PATH, "%(title)s [%(id)s].%(ext)s"),
    "extractor_args": {},
    "verbose": True,
    # Required for modern YouTube JS (n/sig) challenges.
    "remote_components": {"ejs:github"},
}

AUDIO_PLATFORM_OPTIONS = {
    "yt": "bestaudio[ext=m4a]/bestaudio/best",
    "tt": "bestaudio/best",
}


class SelectStatus(str, Enum):
    OK = "ok"
    TOO_LARGE = "too_large"
    FAILED = "failed"


def _extractor_args_for(platform: str, *, use_cookies: bool = False) -> dict:
    if platform != "yt":
        return {}
    # yt-dlp 2026.11.23 chooses clients that still return a direct URL.
    # android_vr on that release often stops at 360p. The old logged-in
    # client tv_downgraded answers "The page needs to be reloaded".
    # mweb/web_creator with account cookies only expose 360p or nothing.
    if use_cookies:
        return {}
    return {}


def _build_opts(platform: str, *, use_cookies: bool = False) -> dict:
    opts = {
        **BASE_OPTS,
        "extractor_args": _extractor_args_for(platform, use_cookies=use_cookies),
    }
    if platform == "yt" and shutil.which("node"):
        opts["js_runtimes"] = {"node": {}}

    if use_cookies:
        cookie_path = get_cookies_path()
        if cookie_path.is_file():
            opts["cookiefile"] = str(cookie_path)
        else:
            logger.warning("use_cookies=True but cookies file missing: %s", cookie_path)

    return opts


def _format_id_from_selection(formats: list[dict]) -> str:
    """Join multi-stream selection into yt-dlp format id (e.g. 136+140)."""
    return "+".join(f["format_id"] for f in formats if f.get("format_id"))


def _selection_size(formats: list[dict]) -> int | None:
    total = 0
    known = False
    for f in formats:
        size = f.get("filesize") or f.get("filesize_approx")
        if size:
            total += size
            known = True
    return total if known else None


def is_h264(vcodec: str) -> bool:
    return vcodec.startswith(("avc", "h264"))


def select_video_formats(
    url: str,
    platform: str,
    *,
    use_cookies: bool = False,
) -> tuple[list[dict], SelectStatus]:
    logger.debug(
        "Searching for the best video format (cookies=%s): %s",
        use_cookies,
        url,
    )

    try:
        with yt_dlp.YoutubeDL({**_build_opts(platform, use_cookies=use_cookies), "format": "bv*"}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception:
        logger.exception("Video selecting error (cookies=%s):", use_cookies)
        return [], SelectStatus.FAILED

    # Reverse yt-dlp's format order so each codec group starts with the best quality.
    formats = list(reversed(info.get("formats") or [info]))
    videos = [fmt for fmt in formats if fmt.get("vcodec") not in (None, "", "none")]
    audios = [fmt for fmt in formats if fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "", "none")]
    candidates = []
    saw_playable_format = False

    for video in sorted(videos, key=lambda fmt: is_h264(fmt["vcodec"]), reverse=True):
        audio_options = audios if video.get("acodec") == "none" and audios else [None]
        for audio in audio_options:
            saw_playable_format = True
            streams = [video, audio] if audio is not None else [video]
            filesize = _selection_size(streams)
            if filesize is None or filesize <= MAX_VIDEO_SIZE:
                candidates.append({
                    "format_id": _format_id_from_selection(streams),
                    "resolution": video.get("resolution") or (
                        f"{video['height']}p" if video.get("height") else None
                    ),
                    "vcodec": video["vcodec"],
                })

    if candidates:
        return candidates, SelectStatus.OK
    return [], SelectStatus.TOO_LARGE if saw_playable_format else SelectStatus.FAILED


def select_audio_info(
    url: str,
    platform: str,
    *,
    use_cookies: bool = False,
) -> tuple[dict | None, SelectStatus]:
    logger.debug(
        "Searching for the best audio format (cookies=%s): %s",
        use_cookies,
        url,
    )

    try:
        ydl_opts = {
            **_build_opts(platform, use_cookies=use_cookies),
            "format": AUDIO_PLATFORM_OPTIONS[platform],
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

            requested_formats = info.get("requested_formats")
            audio_info = requested_formats[-1] if requested_formats else info

            file_size = audio_info.get("filesize") or audio_info.get("filesize_approx")

            if file_size and file_size <= MAX_AUDIO_SIZE:
                return audio_info, SelectStatus.OK

            if file_size:
                logger.warning(
                    "Too big audio (%.3f MB): %s",
                    file_size / 1024 / 1024,
                    url,
                )
                return None, SelectStatus.TOO_LARGE

            return audio_info, SelectStatus.OK

    except yt_dlp.utils.DownloadError:
        logger.exception("Audio selecting error (cookies=%s):", use_cookies)
        return None, SelectStatus.FAILED


def download_video(
    url: str,
    candidates: list[dict],
    platform: str,
    *,
    use_cookies: bool = False,
) -> tuple[str | None, dict | None]:
    for selected_format in candidates:
        filename = _download_video_format(url, selected_format, platform, use_cookies=use_cookies)
        if not filename:
            break
        if os.path.getsize(filename) <= MAX_VIDEO_SIZE:
            return filename, selected_format

        logger.warning("Downloaded video exceeds the size limit (fmt=%s): %s", selected_format["format_id"], url)
        os.remove(filename)

    return None, None


def _download_video_format(
    url: str,
    selected_format: dict,
    platform: str,
    *,
    use_cookies: bool = False,
) -> str | None:
    os.makedirs(OUTPUT_PATH, exist_ok=True)

    ydl_opts = {
        **_build_opts(platform, use_cookies=use_cookies),
        "format": selected_format["format_id"],
        "merge_output_format": "mp4",
    }
    if is_h264(selected_format["vcodec"]):
        ydl_opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            downloaded = (info.get("requested_downloads") or [info])[0]
            filename = downloaded.get("filepath") or ydl.prepare_filename(downloaded)
    except yt_dlp.utils.DownloadError:
        logger.exception(
            "Video download error from %s (cookies=%s)",
            platform,
            use_cookies,
        )
        return None

    logger.debug("Successfully downloaded video %s: %s", filename, url)
    return filename


def download_audio(
    url: str,
    platform: str,
    *,
    use_cookies: bool = False,
) -> str | None:
    os.makedirs(OUTPUT_PATH, exist_ok=True)

    ydl_opts = {
        **_build_opts(platform, use_cookies=use_cookies),
        "format": AUDIO_PLATFORM_OPTIONS[platform],
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": AUDIO_BITRATE,
            }
        ],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            original_filename = ydl.prepare_filename(info)
            filename = os.path.splitext(original_filename)[0] + ".mp3"
    except yt_dlp.utils.DownloadError:
        logger.exception(
            "Audio download error from %s (cookies=%s)",
            platform,
            use_cookies,
        )
        return None

    logger.debug("Successfully downloaded audio %s: %s", filename, url)
    return filename
