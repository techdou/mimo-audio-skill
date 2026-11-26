#!/usr/bin/env python3
"""Shared helpers for MiMo audio scripts.

Standard-library only helpers for OpenAI-compatible MiMo /chat/completions calls.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import time
import urllib.error
import urllib.request
import warnings
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

DEFAULT_BASE_URL = "https://api.xiaomimimo.com/v1"
DEFAULT_ENDPOINT_PATH = "/chat/completions"
AUDIO_SAMPLE_MAX_BASE64_BYTES = 10 * 1024 * 1024
SUPPORTED_AUDIO_SAMPLE_SUFFIXES = {".wav", ".mp3"}
SUPPORTED_AUDIO_MIME = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}


class MiMoHTTPError(RuntimeError):
    """HTTP error that preserves status code and Retry-After header."""

    def __init__(self, status_code: int, body: str, retry_after: Optional[float] = None):
        super().__init__(f"HTTP {status_code}: {body[:1000]}")
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"JSON file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"JSON file must contain an object: {path}")
    return data


def dump_json_file(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


@lru_cache(maxsize=1)
def _load_skill_env() -> None:
    """Load skill-local settings lazily; doc-only checks don't need them."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        warnings.warn(
            "Skill-local .env was not loaded: python-dotenv is not installed. "
            "Install it or set MIMO_API_KEY in the shell.",
            RuntimeWarning,
        )
        return
    load_dotenv(env_path, override=False)


def resolve_api_key(args: Any, config: Dict[str, Any]) -> Optional[str]:
    _load_skill_env()
    env_name = str(config.get("api_key_env", "MIMO_API_KEY"))
    return getattr(args, "api_key", None) or os.getenv(env_name) or config.get("api_key")


def resolve_base_url(args: Any, config: Dict[str, Any]) -> str:
    _load_skill_env()
    env_name = str(config.get("base_url_env", "MIMO_BASE_URL"))
    base_url = (
        getattr(args, "base_url", None)
        or os.getenv(env_name)
        or config.get("default_base_url")
        or DEFAULT_BASE_URL
    )
    return str(base_url).rstrip("/")


def endpoint_from_base_url(base_url: str) -> str:
    return base_url.rstrip("/") + DEFAULT_ENDPOINT_PATH


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        seconds = float(value)
        return seconds if seconds >= 0 else None
    except ValueError:
        return None


def build_auth_headers(api_key: str, auth_mode: str = "api-key") -> Dict[str, str]:
    """Build MiMo authentication headers.

    Official examples use either `api-key: <key>` or OpenAI-style
    `Authorization: Bearer <key>`. This helper intentionally sends only
    one authentication mode at a time to avoid ambiguous credentials.
    """
    mode = (auth_mode or "api-key").strip().lower()
    if mode in {"api-key", "apikey", "api_key"}:
        return {"api-key": api_key}
    if mode in {"bearer", "authorization"}:
        return {"Authorization": f"Bearer {api_key}"}
    raise ValueError("auth_mode must be 'api-key' or 'bearer'")


def post_json(url: str, api_key: str, payload: Dict[str, Any], timeout: int = 120, auth_mode: str = "api-key") -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            **build_auth_headers(api_key, auth_mode),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise MiMoHTTPError(exc.code, body, parse_retry_after(exc.headers.get("Retry-After"))) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"response is not valid JSON: {exc}") from exc


def stream_json_events(url: str, api_key: str, payload: Dict[str, Any], timeout: int = 120, auth_mode: str = "api-key") -> Generator[Dict[str, Any], None, None]:
    """Yield JSON payloads from an SSE-style OpenAI-compatible stream."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **build_auth_headers(api_key, auth_mode),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            buffer = ""
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buffer += chunk.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        value = line[len("data:"):].strip()
                        if value == "[DONE]":
                            return
                        try:
                            yield json.loads(value)
                        except json.JSONDecodeError:
                            continue
            # Some compatible endpoints return a single JSON object despite stream=True.
            leftover = buffer.strip()
            if leftover.startswith("{"):
                try:
                    yield json.loads(leftover)
                except json.JSONDecodeError:
                    pass
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise MiMoHTTPError(exc.code, body, parse_retry_after(exc.headers.get("Retry-After"))) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error: {exc}") from exc


def data_url_from_audio_file(path: Path, *, max_base64_bytes: int = AUDIO_SAMPLE_MAX_BASE64_BYTES) -> str:
    if not path.exists():
        raise FileNotFoundError(f"audio file not found: {path}")
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_AUDIO_SAMPLE_SUFFIXES:
        raise ValueError(f"unsupported audio format {suffix}; only .wav and .mp3 are supported")
    raw = path.read_bytes()
    encoded = base64.b64encode(raw).decode("utf-8")
    if len(encoded.encode("utf-8")) > max_base64_bytes:
        raise ValueError(
            f"base64-encoded audio sample exceeds {max_base64_bytes} bytes; "
            "shorten/compress the mp3/wav sample"
        )
    mime = SUPPORTED_AUDIO_MIME.get(suffix) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    return f"data:{mime};base64,{encoded}"


def strip_data_uri_prefix(data: str) -> str:
    data = data.strip()
    if data.startswith("data:") and "," in data:
        return data.split(",", 1)[1]
    return data


def extract_choice_message(response: Dict[str, Any]) -> Dict[str, Any]:
    try:
        message = response["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("response does not contain choices[0].message") from exc
    if not isinstance(message, dict):
        raise ValueError("choices[0].message is not an object")
    return message


def extract_tts_audio_base64(response: Dict[str, Any]) -> str:
    message = extract_choice_message(response)
    try:
        data = message["audio"]["data"]
    except (KeyError, TypeError) as exc:
        raise ValueError("response does not contain choices[0].message.audio.data") from exc
    if not isinstance(data, str) or not data.strip():
        raise ValueError("audio data is empty or not a string")
    return strip_data_uri_prefix(data)


def extract_text_from_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts).strip()
    return ""


def extract_asr_text(response: Dict[str, Any]) -> str:
    """Best-effort ASR text extractor, preserving raw JSON separately if needed."""
    message = extract_choice_message(response)
    content = message.get("content")
    text = extract_text_from_message_content(content)
    if text:
        return text
    for key in ("text", "transcript", "transcription"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    # Last-resort patterns for provider-specific payloads.
    for key in ("asr", "audio", "result"):
        obj = message.get(key)
        if isinstance(obj, dict):
            for nested_key in ("text", "transcript", "transcription", "content"):
                value = obj.get(nested_key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def with_retries(callable_obj, *, retries: int, sleep_cap: float = 30.0, verbose: bool = False):
    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 2):
        try:
            return callable_obj()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt > retries:
                break
            retry_after = getattr(exc, "retry_after", None)
            if isinstance(exc, MiMoHTTPError) and exc.status_code == 429 and retry_after is not None:
                sleep_seconds = float(retry_after)
            elif isinstance(exc, MiMoHTTPError) and exc.status_code >= 500:
                sleep_seconds = min(2 ** attempt, sleep_cap)
            else:
                sleep_seconds = min(2 ** attempt, sleep_cap)
            if verbose:
                print(f"[WARN] attempt {attempt} failed; retrying in {sleep_seconds:.1f}s: {exc}")
            time.sleep(sleep_seconds)
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Self-update helpers: fetch official docs, probe /v1/models, cache results.
# Used by check_official_docs.py and the TTS/ASR pre-flight hooks.
# ---------------------------------------------------------------------------

DEFAULT_MODELS_PATH = "/models"
DEFAULT_DOC_CACHE_DIR = "output/.doc_cache"


def fetch_text(url: str, timeout: int = 30) -> str:
    """Fetch a URL and return its body as text. Raises RuntimeError on failure."""
    req = urllib.request.Request(url=url, method="GET", headers={"User-Agent": "mimo-skill-selfcheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise MiMoHTTPError(exc.code, body, parse_retry_after(exc.headers.get("Retry-After"))) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc}") from exc


def list_models(api_key: str, base_url: str, auth_mode: str = "api-key", timeout: int = 30) -> List[str]:
    """GET /v1/models and return a list of model IDs. Raises on auth or network failure."""
    url = base_url.rstrip("/") + DEFAULT_MODELS_PATH
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "User-Agent": "mimo-skill-selfcheck/1.0",
            **build_auth_headers(api_key, auth_mode),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise MiMoHTTPError(exc.code, body, parse_retry_after(exc.headers.get("Retry-After"))) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error listing models: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"/v1/models response is not valid JSON: {exc}") from exc
    # OpenAI-style: {"data": [{"id": "..."}, ...]}
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        ids: List[str] = []
        for item in data["data"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                ids.append(item["id"])
        return ids
    raise ValueError(f"/v1/models returned unexpected structure: {str(data)[:200]}")


class DocCache:
    """File-based cache for fetched doc text. Keyed by URL hash."""

    def __init__(self, cache_dir: str = DEFAULT_DOC_CACHE_DIR):
        self.dir = Path(cache_dir)

    def _path_for(self, url: str) -> Path:
        h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return self.dir / f"{h}.txt"

    def get(self, url: str, ttl_hours: float = 24.0) -> Optional[str]:
        """Return cached content if it exists and is younger than ttl_hours."""
        p = self._path_for(url)
        if not p.exists():
            return None
        age = time.time() - p.stat().st_mtime
        if age > ttl_hours * 3600:
            return None
        return p.read_text(encoding="utf-8")

    def set(self, url: str, content: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._path_for(url).write_text(content, encoding="utf-8")



def _clean_enabled() -> bool:
    """Read MIMO_AUDIO_CLEAN_INTERMEDIATES env var as a boolean."""
    _load_skill_env()
    raw = os.getenv("MIMO_AUDIO_CLEAN_INTERMEDIATES", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def cleanup_intermediates(root: Path, logger: Optional[Any] = None) -> List[str]:
    """Remove non-final intermediate files from a mimo pipeline output directory.

    Triggered by env var MIMO_AUDIO_CLEAN_INTERMEDIATES=1/true/yes/on.

    Deletes (豆哥确认的中间产物清单):
      - work/                 (cleaned.txt + segments.json)
      - duration_manifest.json
      - asr_manifest.json
      - merge_manifest.json
      - *.jsonl               (pipeline event log)
      - <log-file>            (human-readable log, passed explicitly if used)

    Preserves (豆哥明确要保留的最终交付):
      - audio/*.wav, audio_manifest.json   (TTS 输出 + 主交付 manifest)
      - full_course.wav                     (--merge 最终音频)
      - player.html                         (--html-player 播放入口)
      - subtitles/*.srt, subtitles/*.vtt    (字幕)
      - asr/*.txt                           (ASR 转写文本)
      - <stem>_with_audio.html              (--inject-html 交付)
      - *.zip                               (--zip 在 root 外,本来就不被扫到)

    Returns the list of removed relative paths for logging.
    Best-effort: OSError on individual files is swallowed.
    """
    if not _clean_enabled():
        return []
    root = Path(root)
    if not root.is_dir():
        return []

    intermediate_files = {"duration_manifest.json", "asr_manifest.json", "merge_manifest.json"}
    removed: List[str] = []

    # 1. 整个 work/ 子目录(cleaned.txt + segments.json)
    work_dir = root / "work"
    if work_dir.is_dir():
        for child in work_dir.rglob("*"):
            if child.is_file():
                try:
                    child.unlink()
                    removed.append(str(child.relative_to(root)))
                except OSError:
                    pass
        try:
            # 删空目录(rglob 自底向上需要倒序)
            for sub in sorted([p for p in work_dir.rglob("*") if p.is_dir()], reverse=True):
                sub.rmdir()
            work_dir.rmdir()
            removed.append("work/")
        except OSError:
            pass

    # 2. root 顶层的中间 manifest 文件
    for name in intermediate_files:
        p = root / name
        if p.is_file():
            try:
                p.unlink()
                removed.append(name)
            except OSError:
                pass

    # 3. *.jsonl 日志(root 下任意位置)
    for p in root.rglob("*.jsonl"):
        if p.is_file():
            try:
                p.unlink()
                removed.append(str(p.relative_to(root)))
            except OSError:
                pass

    if logger is not None and removed:
        logger.info(f"Cleaned intermediate files: {', '.join(removed)}")

    return removed
