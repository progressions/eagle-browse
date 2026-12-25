"""Load Eagle Browse paths and remote settings from a TOML config file.

Search order (later files overlay earlier ones):

  1. ``<library-parent>/eagle-browse.toml`` — usually the Dropbox vault
  2. ``~/.config/eagle-browse/config.toml`` — per-machine overlay
  3. ``$EAGLE_BROWSE_CONFIG`` — explicit file

Keys (paths relative to the file that defined them, unless absolute):

  inbox              intake folder the watcher consumes
  library            ``*.library`` directory, ``http(s)://host:port`` remote server,
                     or ``s3://bucket/prefix`` / ``b2://bucket/prefix`` cloud bucket
  remote_token       optional Bearer token for remote library server
  remote_cache_dir   local disk cache directory for remote thumbs/media
  remote_cache_mb    max disk cache size in MiB (default: 2048)
  s3_endpoint        S3-compatible endpoint URL (e.g. ``https://s3.us-west-004.backblazeb2.com``)
  s3_region          S3 region (default: ``us-west-004``)
  s3_access_key      S3/B2 application key ID
  s3_secret_key      S3/B2 application key secret
  s3_path_style      use path-style URLs (default: true)
  s3_cache_dir       local cache directory for S3/B2 catalog, thumbs, and media
  s3_cache_mb        max local originals LRU cache size in MiB (default: 10240)
  s3_thumb_cache_mb  max local thumbnails LRU cache size in MiB (default: 2048)

Environment overrides (highest priority): ``EAGLE_INBOX``, ``EAGLE_LIBRARY``,
``EAGLE_REMOTE_TOKEN``, ``EAGLE_REMOTE_CACHE_DIR``, ``EAGLE_REMOTE_CACHE_MB``,
``EAGLE_S3_ENDPOINT``, ``EAGLE_S3_REGION``, ``EAGLE_S3_ACCESS_KEY``,
``EAGLE_S3_SECRET_KEY``, ``EAGLE_S3_PATH_STYLE``, ``EAGLE_S3_CACHE_DIR``,
``EAGLE_S3_CACHE_MB``, ``EAGLE_S3_THUMB_CACHE_MB``.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

# Bootstrap only — used to *find* the vault config, not as the inbox path.
_BOOTSTRAP_VAULT = Path.home() / "Dropbox/ISAAC/GENNIE"
_BOOTSTRAP_LIBRARY = _BOOTSTRAP_VAULT / "Eunbi.library"

DEFAULT_SERVER_PORT = 41596
DEFAULT_REMOTE_CACHE_MB = 2048
DEFAULT_S3_REGION = "us-west-004"
DEFAULT_S3_CACHE_MB = 10240
DEFAULT_S3_THUMB_CACHE_MB = 2048


def is_remote_library_spec(value: str | Path | None) -> bool:
    """True when *value* points at a remote Eagle Browse HTTP(S) server."""
    if value is None:
        return False
    text = str(value).strip().lower()
    return text.startswith("http://") or text.startswith("https://")


def is_s3_library_spec(value: str | Path | None) -> bool:
    """True when *value* points at an S3/B2 cloud library (``s3://`` or ``b2://``)."""
    if value is None:
        return False
    text = str(value).strip().lower()
    return text.startswith("s3://") or text.startswith("b2://")


@dataclass(frozen=True)
class Settings:
    inbox: Path
    library: Path
    config_files: tuple[Path, ...]
    inbox_subfolders_as_categories: bool = False
    library_url: str | None = None
    remote_token: str | None = None
    remote_cache_dir: Path | None = None
    remote_cache_mb: int = DEFAULT_REMOTE_CACHE_MB
    s3_endpoint: str | None = None
    s3_region: str = DEFAULT_S3_REGION
    s3_access_key: str | None = None
    s3_secret_key: str | None = None
    s3_path_style: bool = True
    s3_cache_dir: Path | None = None
    s3_cache_mb: int = DEFAULT_S3_CACHE_MB
    s3_thumb_cache_mb: int = DEFAULT_S3_THUMB_CACHE_MB

    @property
    def library_spec(self) -> str | Path:
        return self.library_url if self.library_url else self.library


def _read_toml(path: Path) -> dict[str, object]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _as_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _resolve(value: str, origin: Path) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = (origin.parent / p).resolve()
    return p


def _candidate_files() -> list[Path]:
    files: list[Path] = []
    env_lib = os.environ.get("EAGLE_LIBRARY")
    if env_lib and not is_remote_library_spec(env_lib) and not is_s3_library_spec(env_lib):
        lib_hint = Path(env_lib).expanduser()
        files.append(lib_hint.parent / "eagle-browse.toml")
    elif not env_lib:
        files.append(_BOOTSTRAP_LIBRARY.parent / "eagle-browse.toml")
    files.append(Path.home() / ".config/eagle-browse/config.toml")
    explicit = os.environ.get("EAGLE_BROWSE_CONFIG")
    if explicit:
        files.append(Path(explicit).expanduser())
    return files


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    return None


def load_settings() -> Settings:
    inbox_val: str | None = None
    inbox_origin: Path | None = None
    library_val: str | None = None
    library_origin: Path | None = None
    remote_token_val: str | None = None
    remote_cache_dir_val: str | None = None
    remote_cache_dir_origin: Path | None = None
    remote_cache_mb_val: int = DEFAULT_REMOTE_CACHE_MB
    s3_endpoint_val: str | None = None
    s3_region_val: str = DEFAULT_S3_REGION
    s3_access_key_val: str | None = None
    s3_secret_key_val: str | None = None
    s3_path_style_val: bool = True
    s3_cache_dir_val: str | None = None
    s3_cache_dir_origin: Path | None = None
    s3_cache_mb_val: int = DEFAULT_S3_CACHE_MB
    s3_thumb_cache_mb_val: int = DEFAULT_S3_THUMB_CACHE_MB
    used: list[Path] = []
    subfolders = False

    for path in _candidate_files():
        if not path.is_file():
            continue
        data = _read_toml(path)
        if isinstance(data.get("inbox_subfolders_as_categories"), bool):
            subfolders = data["inbox_subfolders_as_categories"]
        used.append(path)
        if (v := _as_str(data.get("inbox"))) is not None:
            inbox_val, inbox_origin = v, path
        if (v := _as_str(data.get("library"))) is not None:
            library_val, library_origin = v, path
        if (v := _as_str(data.get("remote_token"))) is not None:
            remote_token_val = v
        if (v := _as_str(data.get("remote_cache_dir"))) is not None:
            remote_cache_dir_val, remote_cache_dir_origin = v, path
        if (mb := _as_int(data.get("remote_cache_mb"))) is not None and mb > 0:
            remote_cache_mb_val = mb
        if (v := _as_str(data.get("s3_endpoint"))) is not None:
            s3_endpoint_val = v
        if (v := _as_str(data.get("s3_region"))) is not None:
            s3_region_val = v
        if (v := _as_str(data.get("s3_access_key"))) is not None:
            s3_access_key_val = v
        if (v := _as_str(data.get("s3_secret_key"))) is not None:
            s3_secret_key_val = v
        if (b := _as_bool(data.get("s3_path_style"))) is not None:
            s3_path_style_val = b
        if (v := _as_str(data.get("s3_cache_dir"))) is not None:
            s3_cache_dir_val, s3_cache_dir_origin = v, path
        if (mb := _as_int(data.get("s3_cache_mb"))) is not None and mb > 0:
            s3_cache_mb_val = mb
        if (mb := _as_int(data.get("s3_thumb_cache_mb"))) is not None and mb > 0:
            s3_thumb_cache_mb_val = mb

    env_inbox = os.environ.get("EAGLE_INBOX")
    if env_inbox:
        inbox = Path(env_inbox).expanduser()
    elif inbox_val and inbox_origin is not None:
        inbox = _resolve(inbox_val, inbox_origin)
    else:
        inbox = _BOOTSTRAP_VAULT / "intake"

    library_url: str | None = None
    env_library = (os.environ.get("EAGLE_LIBRARY") or "").strip()
    if env_library:
        if is_remote_library_spec(env_library) or is_s3_library_spec(env_library):
            library_url = env_library.rstrip("/")
            library = _BOOTSTRAP_LIBRARY
        else:
            library = Path(env_library).expanduser()
    elif library_val and library_origin is not None:
        if is_remote_library_spec(library_val) or is_s3_library_spec(library_val):
            library_url = library_val.rstrip("/")
            library = _BOOTSTRAP_LIBRARY
        else:
            library = _resolve(library_val, library_origin)
    else:
        library = _BOOTSTRAP_LIBRARY

    env_token = (os.environ.get("EAGLE_REMOTE_TOKEN") or "").strip()
    remote_token = env_token or remote_token_val

    env_cache_dir = (os.environ.get("EAGLE_REMOTE_CACHE_DIR") or "").strip()
    if env_cache_dir:
        remote_cache_dir: Path | None = Path(env_cache_dir).expanduser()
    elif remote_cache_dir_val and remote_cache_dir_origin is not None:
        remote_cache_dir = _resolve(remote_cache_dir_val, remote_cache_dir_origin)
    else:
        remote_cache_dir = None

    env_cache_mb = _as_int(os.environ.get("EAGLE_REMOTE_CACHE_MB"))
    if env_cache_mb is not None and env_cache_mb > 0:
        remote_cache_mb = env_cache_mb
    else:
        remote_cache_mb = remote_cache_mb_val

    s3_endpoint = (os.environ.get("EAGLE_S3_ENDPOINT") or "").strip() or s3_endpoint_val
    s3_region = (os.environ.get("EAGLE_S3_REGION") or "").strip() or s3_region_val
    s3_access_key = (os.environ.get("EAGLE_S3_ACCESS_KEY") or "").strip() or s3_access_key_val
    s3_secret_key = (os.environ.get("EAGLE_S3_SECRET_KEY") or "").strip() or s3_secret_key_val
    env_path_style = _as_bool(os.environ.get("EAGLE_S3_PATH_STYLE"))
    s3_path_style = env_path_style if env_path_style is not None else s3_path_style_val

    env_s3_cache_dir = (os.environ.get("EAGLE_S3_CACHE_DIR") or "").strip()
    if env_s3_cache_dir:
        s3_cache_dir: Path | None = Path(env_s3_cache_dir).expanduser()
    elif s3_cache_dir_val and s3_cache_dir_origin is not None:
        s3_cache_dir = _resolve(s3_cache_dir_val, s3_cache_dir_origin)
    else:
        s3_cache_dir = None

    env_s3_cache_mb = _as_int(os.environ.get("EAGLE_S3_CACHE_MB"))
    s3_cache_mb = env_s3_cache_mb if (env_s3_cache_mb is not None and env_s3_cache_mb > 0) else s3_cache_mb_val

    env_s3_thumb_mb = _as_int(os.environ.get("EAGLE_S3_THUMB_CACHE_MB"))
    s3_thumb_cache_mb = (
        env_s3_thumb_mb
        if (env_s3_thumb_mb is not None and env_s3_thumb_mb > 0)
        else s3_thumb_cache_mb_val
    )

    return Settings(
        inbox=inbox.expanduser(),
        library=library.expanduser(),
        config_files=tuple(used),
        inbox_subfolders_as_categories=subfolders,
        library_url=library_url,
        remote_token=remote_token,
        remote_cache_dir=remote_cache_dir,
        remote_cache_mb=remote_cache_mb,
        s3_endpoint=s3_endpoint,
        s3_region=s3_region,
        s3_access_key=s3_access_key,
        s3_secret_key=s3_secret_key,
        s3_path_style=s3_path_style,
        s3_cache_dir=s3_cache_dir,
        s3_cache_mb=s3_cache_mb,
        s3_thumb_cache_mb=s3_thumb_cache_mb,
    )


def inbox_path() -> Path:
    return load_settings().inbox


def library_path() -> Path:
    return load_settings().library


def library_spec() -> str | Path:
    """Configured library target: URL string for remote mode, else local Path."""
    return load_settings().library_spec


# Import-time aliases for existing callers (argparse defaults, etc.)
DEFAULT_INBOX = inbox_path()
DEFAULT_LIBRARY = library_path()
DEFAULT_LIBRARY_SPEC = library_spec()
