#!/usr/bin/python3
import base64
import configparser
import html
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402


def load_application_version() -> str:
    source = Path(__file__).resolve()
    for version_file in (source.with_name("VERSION"), source.parents[1] / "VERSION"):
        try:
            version = version_file.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if version:
            return version
    return "unknown"


def application_build_config_path() -> Path:
    source = Path(__file__).resolve()
    if source.parent.name == "src":
        return source.parents[1] / "build_config.json"
    return source.with_name("build_config.json")


def load_application_update_repository(config_file: Optional[Path] = None) -> str:
    config_file = config_file or application_build_config_path()
    try:
        config = json.loads(config_file.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("配置必须为 JSON 对象")
        repository = config.get("update_repository")
        if (not isinstance(repository, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repository)
                or repository.rsplit("/", 1)[-1] in (".", "..")):
            raise ValueError("update_repository 必须为有效的 GitHub owner/repo")
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"软件更新配置无效（{config_file}）：{error}。请检查配置或重新安装后重启软件。") from error
    return repository


APP_ID = "cn.local.CodeVersionManager"
APP_NAME = "工作空间版本管理"
APP_VERSION = load_application_version()
APPLICATION_PACKAGE = "code-version-manager"
APPLICATION_SOURCE = Path("/usr/lib/code-version-manager/code_version_manager.py")
try:
    UPDATE_REPOSITORY = load_application_update_repository()
    UPDATE_CONFIG_ERROR = ""
except ValueError as error:
    UPDATE_REPOSITORY = ""
    UPDATE_CONFIG_ERROR = str(error)
UPDATE_API_URL = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest" if UPDATE_REPOSITORY else ""
UPDATE_INTERVAL = 24 * 60 * 60
UPDATE_TIMEOUT = 20
UPDATE_MAX_PACKAGE_SIZE = 512 * 1024 * 1024
SOFTWARE_RELEASE_MAX_ASSET_SIZE = 512 * 1024 * 1024
UPDATE_DOWNLOAD_RESPONSE = 101
UPDATE_INSTALL_RESPONSE = 102
UPDATE_CANCEL_RESPONSE = 103
UPDATE_RESTART_RESPONSE = 104
GITHUB_CLI_INSTALL_URL = "https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
GITHUB_CLI_INSTALL_HELP = f"GitHub CLI 官方 Linux 安装说明：\n{GITHUB_CLI_INSTALL_URL}"
HELP_DOCUMENT_NAME = "HELP.md"
HELP_DOCUMENT_SYSTEM_PATH = Path("/usr/share/doc/code-version-manager") / HELP_DOCUMENT_NAME
DEFAULT_REPOSITORY = Path.home() / "catkin_ws"
VERSION_PATTERN = re.compile(r"^v(\d+(?:\.\d+){2,})$")
PRERELEASE_PATTERN = re.compile(
    r"^(v\d+(?:\.\d+){2,})-beta\.(0\.0\.[1-9]\d*|[1-9]\d*)$"
)
METADATA_DIRECTORY = "code-version-manager"
MANIFEST_DIRECTORY = "versions"
MANIFEST_SUFFIX = ".manifest"
REMARK_REF_PREFIX = "refs/notes/code-version-manager/remarks/"
MANAGER_CHANGELOG = "CHANGELOG.rst"
WORKSPACE_CHANGELOG = "CHANGELOG.rst"
WORKSPACE_VERSION = "VERSION"
RECENT_WORKSPACE_LIMIT = 10
OPERATION_LOG_LIMIT = 200
DEFAULT_WINDOW_SIZE = (1120, 720)
DELETE_TAG_RESPONSE = 1
DELETE_COMMIT_RESPONSE = 2
REMOTE_TIMEOUT = 120
PUSH_TIMEOUT = 900
MAX_PUSH_TIMEOUT = 3600
GIT_DEFAULTS_SECTION = "git_defaults"
GITHUB_ACCOUNT_PLACEHOLDER = "<你的GitHub账号>"
GIT_PROVIDER_GITHUB = "github"
GIT_PROVIDER_GITLAB = "gitlab"
GITLAB_DEFAULT_HOST = "https://gitlab.com"
GITLAB_NAMESPACE_PLACEHOLDER = "<GitLab用户或组路径>"
DEFAULT_EXCLUDED_DIRECTORIES = {".git"}
WORKSPACE_GENERATED_FILES = (WORKSPACE_VERSION, WORKSPACE_CHANGELOG)
# Ubuntu's bcompare launcher re-quotes arguments, so this must not end in a backslash.
# The order is the same as Beyond Compare's Name Filters view: include files,
# include folders, then the excluded file/folder masks.
BCOMPARE_FILTER = "*;*;-.git\\;-*.zip;-__pycache__/"
COMPARE_TOOLS = {
    "bcompare": ("Beyond Compare", "bcompare"),
    "meld": ("Meld", "meld"),
    "kdiff3": ("KDiff3", "kdiff3"),
}
DEFAULT_COMPARE_TOOL = "bcompare"

class GitError(RuntimeError):
    pass


class NotGitRepositoryError(GitError):
    """An existing directory has no enclosing Git worktree."""


class RemoteTimeoutError(GitError):
    """The remote result is unknown; callers choose how to handle local work."""


def parse_version_tag(name: str) -> Optional[Tuple[Optional[str], str]]:
    if name.startswith("refs/tags/"):
        name = name[len("refs/tags/"):]
    if VERSION_PATTERN.fullmatch(name):
        return None, name
    parts = name.split("/")
    if len(parts) == 3 and parts[0] == "branches" and PRERELEASE_PATTERN.fullmatch(parts[2]):
        owner = unquote(parts[1])
        if owner and quote(owner, safe="") == parts[1]:
            return owner, parts[2]
    return None


def version_tag_name(owner: str, version: str) -> str:
    return f"branches/{quote(owner, safe='')}/{version}"


def prerelease_sequence(version: str) -> int:
    parsed = PRERELEASE_PATTERN.fullmatch(version)
    return int(parsed.group(2).split(".")[-1]) if parsed else 0


def is_new_prerelease(version: str) -> bool:
    parsed = PRERELEASE_PATTERN.fullmatch(version)
    return bool(parsed and parsed.group(2).startswith("0.0."))


def display_version(name: str) -> str:
    parsed = parse_version_tag(name)
    return f"{parsed[0]}/{parsed[1]}" if parsed and parsed[0] else name


def workspace_version_value(name: str) -> str:
    parsed = parse_version_tag(name)
    if not parsed:
        raise GitError(f"无法将无效版本标签 {name} 写入 VERSION。")
    return parsed[1][1:] if parsed[0] is None else display_version(name)


def canonical_version(value: str, branch: Optional[str] = None) -> str:
    if value.startswith("refs/tags/"):
        value = value[len("refs/tags/"):]
    if parse_version_tag(value):
        return value
    if branch and PRERELEASE_PATTERN.fullmatch(value):
        return version_tag_name(branch, value)
    parts = value.rsplit("/", 1)
    if len(parts) == 2 and parts[0] and PRERELEASE_PATTERN.fullmatch(parts[1]):
        return version_tag_name(*parts)
    return value


def remark_version(ref: str) -> Optional[str]:
    if ref.startswith(REMARK_REF_PREFIX):
        version = ref[len(REMARK_REF_PREFIX):]
        if parse_version_tag(version):
            return version
    return None


def version_sort_key(name: str):
    parsed = parse_version_tag(canonical_version(name))
    if not parsed:
        return ((-1,), 0, 0, name)
    owner, version = parsed
    base = version.split("-beta.", 1)[0]
    return (version_key(base), int(owner is not None), prerelease_sequence(version) if owner else 0, owner or "")


@dataclass(frozen=True)
class BranchInfo:
    name: str
    source: str
    oid: str
    current: bool = False


@dataclass(frozen=True)
class BranchChoice:
    """One user-facing branch row, optionally backed by local and origin refs."""

    name: str
    local: Optional[BranchInfo] = None
    remote: Optional[BranchInfo] = None

    @property
    def current(self) -> bool:
        return bool(self.local and self.local.current)

    @property
    def source(self) -> str:
        return "local" if self.local else "remote"

    @property
    def oid(self) -> str:
        branch = self.local or self.remote
        return branch.oid if branch else ""

    @property
    def label(self) -> str:
        details = []
        if self.local and self.remote:
            details.append("本地+origin")
        elif self.local:
            details.append("本地")
        else:
            details.append("origin")
        return f"{self.name}（{'，'.join(details)}）"

    @property
    def foreground(self) -> Optional[str]:
        return "#32804f" if self.current else None


def combine_branch_choices(
    local_branches: Sequence[BranchInfo],
    remote_branches: Sequence[BranchInfo],
) -> List[BranchChoice]:
    local_by_name = {branch.name: branch for branch in local_branches}
    remote_by_name = {branch.name: branch for branch in remote_branches}
    return [
        BranchChoice(name, local_by_name.get(name), remote_by_name.get(name))
        for name in sorted(set(local_by_name) | set(remote_by_name))
    ]


@dataclass(frozen=True)
class VersionTagInfo:
    ref: str
    owner: Optional[str]
    kind: str
    version: str
    commit: str
    oid: str
    read_only: bool = False

    @property
    def name(self) -> str:
        return self.ref[len("refs/tags/"):]

    @property
    def label(self) -> str:
        return display_version(self.name)


@dataclass(frozen=True)
class MergeState:
    active: bool
    source: str = ""
    conflicts: Tuple[str, ...] = ()
    notice: str = ""
    tool_closed: bool = False
    comparison_ready: bool = False

    @property
    def ready(self) -> bool:
        return self.active and self.tool_closed and self.comparison_ready


@dataclass(frozen=True)
class MergeComparisonSession:
    session_id: str
    source_label: str
    choice_paths: Tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeComparisonResult:
    session: MergeComparisonSession
    changes: Tuple[Tuple[str, str], ...]
    output_signature: str


@dataclass(frozen=True)
class BranchDeletionPlan:
    name: str
    local_refs: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class RemoteBranchDeletionPlan:
    remote_url: str
    name: str
    refs: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class BranchDeletionPreview:
    name: str
    local: Optional[BranchDeletionPlan]
    remote: Optional[RemoteBranchDeletionPlan]
    remote_error: str = ""


@dataclass(frozen=True)
class VersionDeletionPlan:
    version: str
    branch: str
    tag_oid: str
    head_oid: str
    parent_oid: str = ""
    base_version: str = ""
    base_oid: str = ""
    commit_error: str = ""
    remark_oid: Optional[str] = None

    @property
    def can_delete_commit(self) -> bool:
        return bool(self.parent_oid and not self.commit_error)


@dataclass(frozen=True)
class VersionRemarkSnapshot:
    repository: Path
    version: str
    branch: str
    tag_oid: str
    commit_oid: str
    remark_oid: Optional[str]
    text: str


@dataclass(frozen=True)
class RecoveryCleanupEntry:
    name: str
    signature: str
    size: int
    refs: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class RecoveryCleanupPlan:
    root: Path
    root_identity: Tuple[int, ...]
    entries: Tuple[RecoveryCleanupEntry, ...]
    preserved: Tuple[Tuple[str, str], ...]

    @property
    def size(self) -> int:
        return sum(entry.size for entry in self.entries)


@dataclass(frozen=True)
class BranchMergePlan:
    source: str
    source_tag: str
    source_oid: str
    target_version: str
    target_oid: str
    local_refs: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class RemoteSyncSnapshot:
    """Keep all observed refs; scope determines which refs may be replaced."""

    remote_url: str
    branch_ref: str
    refs: Tuple[Tuple[str, str], ...]
    scope: str = "branch"


@dataclass(frozen=True)
class RefDifference:
    ref: str
    local_oid: Optional[str]
    remote_oid: Optional[str]


@dataclass(frozen=True)
class SyncCommit:
    oid: str
    date: str
    subject: str
    versions: Tuple[str, ...] = ()
    version_note: str = ""


@dataclass(frozen=True)
class RefComparison:
    difference: RefDifference
    local: Optional[SyncCommit]
    remote: Optional[SyncCommit]
    relationship: str
    local_count: int = 0
    remote_count: int = 0

    @property
    def name(self) -> str:
        ref = self.difference.ref
        version = remark_version(ref)
        if version is not None:
            return "版本备注 " + display_version(version)
        if ref.startswith("refs/heads/"):
            return "分支 " + ref[len("refs/heads/"):]
        return "版本 " + display_version(ref[len("refs/tags/"):])

    @property
    def summary(self) -> str:
        return {
            "same": "两边指向同一提交",
            "tag_changed": "代码提交相同，标签信息不同",
            "remark_changed": "版本备注不同",
            "local_ahead": f"本地较新，领先远程 {self.local_count} 个提交",
            "remote_ahead": f"远程较新，领先本地 {self.remote_count} 个提交",
            "diverged": (
                f"双方已分叉：本地独有 {self.local_count} 个提交，"
                f"远程独有 {self.remote_count} 个提交，无法简单判断新旧"
            ),
            "unrelated": "双方没有共同提交历史，无法判断新旧",
            "local_only": "仅本地存在（不能据此判断新旧）",
            "remote_only": "仅远程存在（不能据此判断新旧）",
            "unknown": "提交历史不完整或无法读取，暂时无法判断新旧",
        }[self.relationship]

    def effect(self, direction: str) -> str:
        target = "本地" if direction == "local" else "远程"
        source_oid = self.difference.remote_oid if direction == "local" else self.difference.local_oid
        target_oid = self.difference.local_oid if direction == "local" else self.difference.remote_oid
        if source_oid == target_oid:
            return "保持一致，无需修改"
        if remark_version(self.difference.ref) is not None:
            source = self.remote if direction == "local" else self.local
            if source is None or not source.version_note:
                return f"将清空{target}的此版本备注"
            return f"将{'新增' if not target_oid else '覆盖'}{target}的此版本备注"
        if not source_oid:
            if self.difference.ref.startswith("refs/heads/"):
                return f"将删除{target}的此分支"
            return f"将删除{target}的此版本标签"
        if not target_oid:
            kind = "分支" if self.difference.ref.startswith("refs/heads/") else "版本标签"
            return f"将在{target}新增此{kind}"
        if self.relationship == "tag_changed":
            return f"将替换{target}的标签信息，指向的代码提交相同"
        if self.relationship in ("local_ahead", "remote_ahead"):
            source_ahead = (
                self.relationship == "remote_ahead" if direction == "local"
                else self.relationship == "local_ahead"
            )
            count = self.local_count or self.remote_count
            if self.difference.ref.startswith("refs/tags/"):
                return f"将把{target}的此标签改为指向{'较新' if source_ahead else '较旧'}的提交"
            if source_ahead:
                return f"将更新{target}，补入 {count} 个提交"
            return f"将回退{target}，移出该分支的 {count} 个提交"
        if self.relationship in ("diverged", "unrelated"):
            return f"将覆盖{target}的历史，请先核对双方修改"
        return f"将覆盖{target}，当前无法确认是否会回退"


@dataclass(frozen=True)
class RemoteSyncStatus:
    state: str
    message: str
    can_sync_local: bool = False
    can_sync_remote: bool = False
    local_changes: Tuple[RefDifference, ...] = ()
    remote_changes: Tuple[RefDifference, ...] = ()
    remote_refs: Tuple[Tuple[str, str], ...] = ()
    local_message: str = ""
    remote_message: str = ""
    comparisons: Tuple[RefComparison, ...] = ()
    comparison_error: str = ""
    snapshot: Optional[RemoteSyncSnapshot] = None


def settings_file_path() -> Path:
    return Path(GLib.get_user_config_dir()) / "code-version-manager" / "settings.ini"


def help_document_candidates() -> Tuple[Path, ...]:
    """Return installed and source-tree locations for the user help document."""
    source_path = Path(__file__).resolve().parents[1] / HELP_DOCUMENT_NAME
    return HELP_DOCUMENT_SYSTEM_PATH, source_path


def help_document_path() -> Path:
    for candidate in help_document_candidates():
        if candidate.is_file():
            return candidate
    searched = "、".join(str(path) for path in help_document_candidates())
    raise GitError(f"找不到帮助文件 HELP.md。已检查：{searched}")


def _read_settings(
    config_file: Path, *, strict: bool = False,
) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        descriptor = os.open(str(config_file), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError("设置目标必须是普通文件，不能是链接或特殊文件。")
            parser.read_file(handle)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, configparser.Error) as error:
        if strict:
            raise GitError(f"无法读取设置文件 {config_file}：{error}") from error
        return configparser.ConfigParser(interpolation=None)
    return parser


def _save_settings(parser: configparser.ConfigParser, config_file: Path) -> None:
    """Atomically save user settings without discarding other sections."""
    config_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        info = config_file.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise GitError(f"无法写入设置文件 {config_file}：目标必须是普通文件。")
        existing_mode = stat.S_IMODE(info.st_mode)
    except FileNotFoundError:
        existing_mode = 0o600
    descriptor, name = tempfile.mkstemp(prefix=".settings-", dir=str(config_file.parent))
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            parser.write(handle)
            os.fchmod(handle.fileno(), existing_mode)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, config_file)
        directory_fd = os.open(str(config_file.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class ApplicationRelease:
    version: str
    tag: str
    notes: str
    page_url: str
    package_url: str
    package_size: int
    checksum_url: str
    checksum_size: int

    @property
    def filename(self) -> str:
        return f"{APPLICATION_PACKAGE}_{self.version}_all.deb"


@dataclass(frozen=True)
class DownloadedApplicationUpdate:
    release: ApplicationRelease
    path: Path
    sha256: str


class UpdateCancelled(GitError):
    pass


class ApplicationUpdateRateLimitError(GitError):
    def __init__(self, retry_at: float):
        self.retry_at = retry_at
        super().__init__(application_update_retry_message(retry_at))


def _application_update_retry_timestamp(value) -> float:
    try:
        timestamp = float(value)
        if not math.isfinite(timestamp) or timestamp <= 0:
            return 0
        # Only accept timestamps that can also be displayed in the local timezone.
        datetime.fromtimestamp(timestamp).astimezone()
        return timestamp
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def application_update_retry_until(config_file: Optional[Path] = None) -> float:
    parser = _read_settings(config_file or settings_file_path())
    return _application_update_retry_timestamp(parser.get("updates", "retry_until", fallback="0"))


def application_update_retry_message(retry_at: float) -> str:
    reset = datetime.fromtimestamp(retry_at).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z（UTC%z）")
    minutes = max(0, math.ceil((retry_at - time.time()) / 60))
    return f"GitHub API 已限流，预计于 {reset} 后可重试（本地时间，约需等待 {minutes} 分钟）。"


def application_update_settings(config_file: Optional[Path] = None) -> Tuple[bool, float]:
    parser = _read_settings(config_file or settings_file_path())
    try:
        automatic = parser.getboolean("updates", "auto_check", fallback=True)
    except ValueError:
        automatic = True
    try:
        last_success = parser.getfloat("updates", "last_success", fallback=0)
        if not 0 <= last_success <= time.time():
            last_success = 0
    except ValueError:
        last_success = 0
    return automatic, last_success


def save_application_update_settings(
    automatic: Optional[bool] = None, last_success: Optional[float] = None,
    config_file: Optional[Path] = None, retry_until: Optional[float] = None,
) -> None:
    config_file = config_file or settings_file_path()
    parser = _read_settings(config_file, strict=True)
    if not parser.has_section("updates"):
        parser.add_section("updates")
    if automatic is not None:
        parser.set("updates", "auto_check", "true" if automatic else "false")
    if last_success is not None:
        parser.set("updates", "last_success", str(last_success))
    if retry_until is not None:
        parser.set("updates", "retry_until", str(retry_until))
    _save_settings(parser, config_file)


def application_update_due(now: Optional[float] = None) -> bool:
    automatic, last_success = application_update_settings()
    now = time.time() if now is None else now
    return automatic and now >= application_update_retry_until() and now - last_success >= UPDATE_INTERVAL


def _validate_application_version(version: str) -> None:
    # Versions also become asset names and local file names: never accept paths.
    if not re.fullmatch(r"[0-9][0-9A-Za-z.+~:-]{0,99}", version):
        raise GitError("软件发行版本号无效。")
    result = subprocess.run(["/usr/bin/dpkg", "--validate-version", version],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise GitError("软件发行版本号不符合 Debian 版本规则。")


def application_version_is_newer(candidate: str, current: str) -> bool:
    _validate_application_version(candidate)
    _validate_application_version(current)
    result = subprocess.run(["/usr/bin/dpkg", "--compare-versions", candidate, "gt", current],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode not in (0, 1):
        raise GitError("无法比较软件发行版本。")
    return result.returncode == 0


def _validate_update_url(url: str) -> str:
    if UPDATE_CONFIG_ERROR:
        raise GitError(UPDATE_CONFIG_ERROR)
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.netloc != parsed.hostname or parsed.fragment):
        raise GitError("升级下载地址必须使用受信任的 GitHub HTTPS 地址。")
    if url == UPDATE_API_URL:
        return url
    if (parsed.hostname == "github.com" and not parsed.query
            and parsed.path.startswith(f"/{UPDATE_REPOSITORY}/releases/download/")):
        return url
    if parsed.hostname in ("release-assets.githubusercontent.com", "objects.githubusercontent.com"):
        return url
    raise GitError("升级下载地址不属于指定 GitHub 项目或官方资产服务器。")


class _UpdateRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_update_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_update_url(url: str):
    _validate_update_url(url)
    request = Request(url, headers={"User-Agent": f"{APPLICATION_PACKAGE}/{APP_VERSION}",
                                   "Accept": "application/vnd.github+json" if url == UPDATE_API_URL
                                   else "application/octet-stream"})
    return build_opener(_UpdateRedirectHandler()).open(request, timeout=UPDATE_TIMEOUT)


def _application_update_rate_limit_retry_at(error: HTTPError) -> float:
    headers = error.headers or {}
    now = time.time()
    candidates = []
    if headers.get("X-RateLimit-Remaining", "").strip() == "0":
        try:
            candidates.append(int(headers.get("X-RateLimit-Reset", "")))
        except (ValueError, TypeError):
            pass
    retry_after = headers.get("Retry-After", "").strip()
    if retry_after:
        try:
            if re.fullmatch(r"[0-9]+", retry_after):
                candidates.append(now + int(retry_after))
            else:
                reset = parsedate_to_datetime(retry_after)
                if reset.tzinfo is None:
                    reset = reset.replace(tzinfo=timezone.utc)
                candidates.append(reset.timestamp())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    deadlines = [_application_update_retry_timestamp(value) for value in candidates]
    return max((deadline for deadline in deadlines if deadline > now), default=0)


def check_application_update() -> Optional[ApplicationRelease]:
    if UPDATE_CONFIG_ERROR:
        raise GitError(UPDATE_CONFIG_ERROR)
    try:
        with _open_update_url(UPDATE_API_URL) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise GitError("软件发行信息过大，已停止检查。")
        record = json.loads(raw.decode("utf-8"))
        if not isinstance(record, dict):
            raise ValueError("invalid release")
        if record.get("draft") or record.get("prerelease"):
            return None
        tag = record.get("tag_name", "")
        if not isinstance(tag, str) or not tag.startswith("v"):
            raise GitError("软件发行标签应为 v<软件版本>。")
        version = tag[1:]
        _validate_application_version(version)
        filename = f"{APPLICATION_PACKAGE}_{version}_all.deb"
        assets = record.get("assets", [])
        if not isinstance(assets, list) or any(not isinstance(asset, dict) for asset in assets):
            raise ValueError("invalid assets")
        selected = []
        for name, limit in ((filename, UPDATE_MAX_PACKAGE_SIZE), (filename + ".sha256", 4096)):
            matches = [asset for asset in assets if asset.get("name") == name]
            if len(matches) != 1:
                raise GitError(f"正式发行版缺少唯一附件：{name}。请联系发布者。")
            asset = matches[0]
            expected_url = (f"https://github.com/{UPDATE_REPOSITORY}/releases/download/"
                            f"{quote(tag, safe='')}/{quote(name, safe='')}")
            if asset.get("browser_download_url") != expected_url:
                raise GitError("升级包附件地址与软件发行标签不匹配。")
            size = asset.get("size")
            if type(size) is not int or not 0 < size <= limit:
                raise GitError("升级包附件大小无效。")
            selected.append((expected_url, size))
        return ApplicationRelease(version, tag, str(record.get("body") or "暂无更新说明。"),
                                  f"https://github.com/{UPDATE_REPOSITORY}/releases/tag/{quote(tag, safe='')}",
                                  *selected[0], *selected[1])
    except HTTPError as error:
        if error.code == 404:
            return None
        if error.code in (403, 429):
            retry_at = _application_update_rate_limit_retry_at(error)
            if retry_at:
                raise ApplicationUpdateRateLimitError(retry_at) from error
            raise GitError("GitHub 拒绝检查请求或 API 已限流，请稍后重试。") from error
        raise GitError(f"检查软件更新失败：GitHub HTTP {error.code}。") from error
    except (URLError, OSError) as error:
        raise GitError(f"无法连接软件更新服务器：{error}。请检查网络后重试。") from error
    except (ValueError, TypeError, UnicodeError) as error:
        raise GitError("无法解析 GitHub 软件发行信息。") from error


def application_update_cache() -> Path:
    application = Path(GLib.get_user_cache_dir()) / APPLICATION_PACKAGE
    root = application / "updates"
    for directory in (application, root):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise GitError("软件更新缓存目录不能是符号链接或特殊文件。")
    return root


def validate_application_package(path: Path, release: ApplicationRelease, expected_hash: str) -> None:
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != release.package_size:
            raise GitError("升级包不是完整的普通 deb 文件。")
        digest = hashlib.sha256()
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected_hash:
        raise GitError("升级包 SHA-256 校验失败，请重新下载。")
    result = subprocess.run(["/usr/bin/dpkg-deb", "--show",
                             "--showformat=${Package}\n${Version}\n${Architecture}\n", str(path)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    if result.returncode or result.stdout.splitlines() != [APPLICATION_PACKAGE, release.version, "all"]:
        raise GitError("deb 内的包名、版本或架构不匹配，已停止安装。")


def download_application_update(
    release: ApplicationRelease, cancel: threading.Event, progress=None,
) -> DownloadedApplicationUpdate:
    root = Path(tempfile.mkdtemp(prefix="download-", dir=str(application_update_cache())))
    completed = False
    try:
        if cancel.is_set():
            raise UpdateCancelled("下载已取消。")
        with _open_update_url(release.checksum_url) as response:
            checksum = response.read(4097)
        if len(checksum) != release.checksum_size or len(checksum) > 4096:
            raise GitError("校验文件大小不匹配。")
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *]" + re.escape(release.filename) + r"\r?\n?",
                             checksum.decode("ascii"))
        if not match:
            raise GitError("升级包 SHA-256 校验文件格式无效。")
        expected_hash = match.group(1).lower()
        temporary = root / (release.filename + ".part")
        downloaded = 0
        started = time.monotonic()
        with _open_update_url(release.package_url) as response, temporary.open("xb") as output:
            temporary.chmod(0o600)
            while True:
                if cancel.is_set():
                    raise UpdateCancelled("下载已取消。")
                if time.monotonic() - started > 900:
                    raise GitError("升级包下载超过 15 分钟，请稍后重试。")
                block = response.read(64 * 1024)
                if not block:
                    break
                downloaded += len(block)
                if downloaded > release.package_size:
                    raise GitError("升级包大小超过发行信息中的大小。")
                output.write(block)
                if progress:
                    progress(downloaded, release.package_size)
            output.flush()
            os.fsync(output.fileno())
        if cancel.is_set():
            raise UpdateCancelled("下载已取消。")
        validate_application_package(temporary, release, expected_hash)
        if cancel.is_set():
            raise UpdateCancelled("下载已取消。")
        final = root / release.filename
        os.replace(temporary, final)
        completed = True
        return DownloadedApplicationUpdate(release, final, expected_hash)
    except (URLError, OSError, UnicodeError) as error:
        raise GitError(f"下载软件更新失败：{error}") from error
    finally:
        if not completed:
            shutil.rmtree(root)


def installed_application() -> bool:
    return Path(__file__).resolve() == APPLICATION_SOURCE


def install_application_update(update: DownloadedApplicationUpdate) -> str:
    if not installed_application():
        raise GitError("源码运行时请按安装指南手动安装已下载的 deb。")
    validate_application_package(update.path, update.release, update.sha256)
    log_path = update.path.parent / "install.log"
    descriptor = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as log:
        try:
            # APT must never wait for terminal input or remove another package.
            result = subprocess.run(["/usr/bin/pkexec", "/usr/bin/apt-get", "--yes",
                                     "--no-remove", "-o", "Dpkg::Options::=--force-confold",
                                     "install", str(update.path)],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        except OSError as error:
            raise GitError(f"无法启动系统安装程序：{error}。安装日志：{log_path}") from error
    if result.returncode:
        detail = log_path.read_text(encoding="utf-8", errors="replace")[-12000:]
        reason = ("管理员授权已取消或未获准。" if result.returncode in (126, 127)
                  else "系统安装未完成，请检查 APT 锁占用、依赖或网络后重试。")
        raise GitError(f"{reason}\n安装包：{update.path}\n安装日志：{log_path}\n\n{detail}")
    query = subprocess.run(["/usr/bin/dpkg-query", "--show",
                            "--showformat=${Status}\n${Version}\n", APPLICATION_PACKAGE],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if query.returncode or query.stdout.splitlines() != ["install ok installed", update.release.version]:
        raise GitError(f"安装程序已结束，但未确认目标版本安装成功。请核对系统包状态。安装日志：{log_path}")
    return f"软件 {update.release.version} 已安装。安装日志：{log_path}"


@dataclass(frozen=True)
class SoftwareReleasePackage:
    path: Path
    version: str
    size: int
    sha256: str
    name: str
    architecture: str

    @property
    def tag(self) -> str:
        return "v" + self.version

    @property
    def checksum_path(self) -> Path:
        return self.path.with_name(self.path.name + ".sha256")

    @property
    def assets(self) -> Tuple[Path, ...]:
        return self.path, self.checksum_path


@dataclass(frozen=True)
class SoftwareReleaseBatch:
    packages: Tuple[SoftwareReleasePackage, ...]

    def __post_init__(self):
        if not self.packages:
            raise GitError("请至少选择一个 deb。")
        if len({(item.name, item.version) for item in self.packages}) != 1:
            raise GitError("同一次发布的 deb 包名和版本必须一致。")
        if len({item.architecture for item in self.packages}) != len(self.packages):
            raise GitError("同一次发布不能包含重复架构。")
        filenames = [path.name for path in self.assets]
        if len(set(filenames)) != len(filenames):
            raise GitError("同一次发布不能包含同名附件，请调整文件名后重新选择。")

    @property
    def version(self) -> str:
        return self.packages[0].version

    @property
    def tag(self) -> str:
        return self.packages[0].tag

    @property
    def assets(self) -> Tuple[Path, ...]:
        return tuple(path for package in self.packages for path in package.assets)

    def cleanup(self) -> None:
        for package in self.packages:
            shutil.rmtree(package.path.parent, ignore_errors=True)


def validate_release_repository(value: str) -> str:
    candidate = value.strip()
    if candidate.startswith("https://"):
        try:
            parsed = urlsplit(candidate)
            if (parsed.netloc != "github.com" or parsed.query or parsed.fragment
                    or parsed.username or parsed.password):
                raise ValueError("host")
            candidate = parsed.path.strip("/")
        except ValueError as error:
            raise GitError("发布目标须为 github.com 仓库地址。") from error
        if candidate.endswith("/releases"):
            candidate = candidate[:-len("/releases")]
    if candidate.endswith(".git"):
        candidate = candidate[:-4]
    coordinates = github_repository_coordinates("https://github.com/" + candidate)
    if coordinates is None or candidate != "/".join(coordinates):
        raise GitError("发布目标须为 owner/repo 或 GitHub 仓库、Releases 链接。")
    return candidate


@dataclass(frozen=True)
class SoftwareReleaseTarget:
    repository: str
    repository_id: int
    private: bool
    default_branch: str
    branch_oid: str


@dataclass(frozen=True)
class SoftwareReleaseRepositoryCreationPlan:
    repository: str
    account: str
    private: bool


@dataclass(frozen=True)
class SoftwareReleaseRepositoryCreationResult:
    plan: SoftwareReleaseRepositoryCreationPlan
    target: Optional[SoftwareReleaseTarget]
    message: str

    @property
    def url(self) -> str:
        repository = self.target.repository if self.target is not None else self.plan.repository
        return f"https://github.com/{repository}"


@dataclass(frozen=True)
class SoftwareReleaseAsset:
    asset_id: int
    name: str
    size: int
    digest: str
    updated_at: str
    state: str


@dataclass(frozen=True)
class SoftwareReleaseState:
    release_id: int
    tag: str
    draft: bool
    prerelease: bool
    title: str
    notes: str
    updated_at: str
    assets: Tuple[SoftwareReleaseAsset, ...]
    repository: str

    @property
    def url(self) -> str:
        action = "/edit/" if self.draft else "/tag/"
        return f"https://github.com/{self.repository}/releases{action}" + quote(self.tag, safe="")


@dataclass(frozen=True)
class SoftwareReleasePlan:
    batch: SoftwareReleaseBatch
    target: SoftwareReleaseTarget
    title: str
    notes: str
    tag_oid: str
    commit_oid: str
    existing_release: Optional[SoftwareReleaseState]
    latest: Optional[SoftwareReleaseState]
    make_latest: bool = True


@dataclass(frozen=True)
class SoftwareReleaseResult:
    url: str
    confirmed: bool
    message: str


def _release_file_hash(path: Path) -> str:
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise GitError("发布附件必须是普通文件。")
        digest = hashlib.sha256()
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def prepare_software_release(source: Path, cancel: threading.Event) -> SoftwareReleasePackage:
    if not source.name or any(ord(char) < 32 or 127 <= ord(char) <= 159 or char == "\\" for char in source.name):
        raise GitError("发布附件名不能包含控制字符或反斜杠。")
    root = Path(tempfile.mkdtemp(prefix="publish-", dir=str(application_update_cache())))
    try:
        target = root / source.name
        descriptor = os.open(str(source), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle, target.open("xb") as output:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= SOFTWARE_RELEASE_MAX_ASSET_SIZE:
                raise GitError("请选择不超过 512 MiB 的普通 deb 文件。")
            copied = 0
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                if cancel.is_set():
                    raise UpdateCancelled("准备发布已取消。")
                copied += len(block)
                if copied > before.st_size:
                    raise GitError("选择的 deb 在复制期间发生变化，请重新选择。")
                output.write(block)
            after = os.fstat(handle.fileno())
            if copied != before.st_size or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise GitError("选择的 deb 在复制期间发生变化，请重新选择。")
        identity = subprocess.run(["/usr/bin/dpkg-deb", "--show",
                                   "--showformat=${Package}\n${Version}\n${Architecture}\n", str(target)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        fields = identity.stdout.splitlines()
        if (identity.returncode or len(fields) != 3
                or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", fields[0])
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", fields[2])):
            raise GitError("所选 deb 的包名或架构无效。")
        name, version, architecture = fields
        _validate_application_version(version)
        valid_tag = subprocess.run(["git", "check-ref-format", "refs/tags/v" + version],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if valid_tag.returncode:
            raise GitError("软件版本无法组成有效 Git 标签 v<版本>，请调整 deb 版本后重试。")
        digest = _release_file_hash(target)
        adjacent = source.with_name(source.name + ".sha256")
        if os.path.lexists(str(adjacent)):
            descriptor = os.open(str(adjacent), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise GitError("相邻校验文件必须是普通文件。")
                try:
                    checksum = handle.read(4097).decode("utf-8")
                except UnicodeDecodeError as error:
                    raise GitError("相邻 SHA-256 校验文件须为 UTF-8 文本。") from error
            match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)\r?\n?", checksum)
            if (not match or match.group(1).lower() != digest
                    or match.group(2).rstrip("\r") != source.name):
                raise GitError("相邻 SHA-256 校验文件与所选 deb 不一致。")
        package = SoftwareReleasePackage(target, version, copied, digest, name, architecture)
        package.checksum_path.write_text(f"{digest}  {target.name}\n", encoding="utf-8")
        for asset in package.assets:
            asset.chmod(0o400)
        if cancel.is_set():
            raise UpdateCancelled("准备发布已取消。")
        return package
    except Exception:
        shutil.rmtree(root)
        raise


def prepare_software_release_batch(sources: Sequence[Path], cancel: threading.Event) -> SoftwareReleaseBatch:
    packages = []
    try:
        for source in sources:
            packages.append(prepare_software_release(source, cancel))
        return SoftwareReleaseBatch(tuple(sorted(packages, key=lambda item: item.architecture)))
    except Exception:
        for package in packages:
            shutil.rmtree(package.path.parent, ignore_errors=True)
        raise


def software_release_terminal_command() -> List[str]:
    executable = shutil.which("gnome-terminal")
    if executable:
        return [executable, "--wait", "--"]
    executable = shutil.which("x-terminal-emulator")
    return [executable, "-e"] if executable else []


def software_release_dependency_message() -> str:
    messages = []
    if not shutil.which("gh"):
        messages.append("未安装 GitHub CLI（gh）。请按以下官方说明安装后重试。")
    if not software_release_terminal_command():
        messages.append("找不到桌面终端。请安装桌面终端（如 gnome-terminal）后重试登录；已登录时仍可检查登录和发布。")
    if messages:
        messages.append(GITHUB_CLI_INSTALL_HELP)
    return "\n\n".join(messages)


class SoftwareReleasePublisher:
    """Publish application packages; never read or mutate a workspace repository."""

    def __init__(self, repository: str = "", cancel: Optional[threading.Event] = None, progress=None):
        self.repository = validate_release_repository(repository) if repository else ""
        self.cancel = cancel if cancel is not None else threading.Event()
        self.progress = progress or (lambda _message, _fraction: None)
        self.executable = shutil.which("gh")

    @property
    def api_path(self) -> str:
        if not self.repository:
            raise GitError("请填写发布目标仓库。")
        return "repos/" + self.repository

    @property
    def web_url(self) -> str:
        return f"https://github.com/{self.repository}/releases"

    def _run(self, arguments: Sequence[str], data: Optional[bytes] = None,
             output=None, timeout: int = 120, raw_command: bool = False):
        if not self.executable:
            raise GitError("未安装 GitHub CLI（gh）。请按以下官方说明安装后重试。\n\n"
                           + GITHUB_CLI_INSTALL_HELP)
        if self.cancel.is_set():
            raise UpdateCancelled("发布已取消。")
        environment = os.environ.copy()
        environment.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_PAGER="cat")
        environment.pop("GH_DEBUG", None)
        if raw_command:
            environment.pop("GH_PROMPT_DISABLED", None)
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
            if data is not None:
                stdin.write(data)
                stdin.seek(0)
            command = list(arguments) if raw_command else [self.executable, *arguments]
            with subprocess.Popen(command, stdin=stdin, stdout=output or stdout, stderr=stderr,
                                  env=environment, cwd=tempfile.gettempdir(), start_new_session=True) as process:
                started = time.monotonic()
                try:
                    while process.poll() is None:
                        if self.cancel.wait(0.1):
                            raise UpdateCancelled("发布已取消。")
                        if time.monotonic() - started > timeout:
                            raise GitError("GitHub 操作超时。")
                except BaseException:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                    raise
                stdout.seek(0)
                stderr.seek(0)
                return process.returncode, stdout.read(4 * 1024 * 1024), stderr.read(16000)

    def check_tools(self, capability: str = "publish") -> None:
        commands = [(["api", "--help"], ("--hostname", "--method")),
                    (["auth", "status", "--help"], ("--hostname",))]
        if capability == "login":
            commands.append((["auth", "login", "--help"], ("--web", "--git-protocol", "--skip-ssh-key")))
        elif capability == "create":
            commands.append((["repo", "create", "--help"], ("--public", "--private")))
        elif capability == "publish":
            commands.extend([(["api", "--help"], ("--input", "--header")),
                             (["release", "create", "--help"], ("--verify-tag", "--draft", "--notes-file"))])
        for command, required in commands:
            code, stdout, stderr = self._run(command)
            help_text = (stdout + stderr).decode("utf-8", errors="replace")
            if code or any(flag not in help_text for flag in required):
                raise GitError("GitHub CLI 版本不支持当前操作所需的能力，请按以下官方说明升级 gh。\n\n"
                               + GITHUB_CLI_INSTALL_HELP)

    def _api(self, method: str, path: str, payload=None, missing: bool = False):
        if path != "user" and (path != self.api_path and not path.startswith(self.api_path + "/")):
            raise GitError("拒绝访问其他发布目标。")
        arguments = ["api", "--hostname", "github.com", "--method", method, path,
                     "--header", "Accept: application/vnd.github+json"]
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            arguments.extend(["--input", "-"])
        code, stdout, stderr = self._run(arguments, data=data)
        if code:
            message = stderr.decode("utf-8", errors="replace")
            if missing and re.search(r"HTTP 404\b", message):
                return None
            if (method == "GET" and self.repository and path == self.api_path
                    and re.search(r"HTTP 404\b", message)):
                raise GitError(f"目标仓库 {self.repository} 不存在或当前账号无权访问。\n"
                               "请核对登录账号和仓库地址；尚未创建时可点击“创建发行仓库”。\n"
                               f"https://github.com/{self.repository}")
            if (missing and method == "GET" and path.startswith(self.api_path + "/git/ref/")
                    and re.search(r"HTTP 409\b", message)):
                # GitHub returns 409 instead of 404 for refs in empty repositories.
                return None
            if re.search(r"HTTP (401|403)\b", message):
                raise GitError("GitHub 登录已失效、账号无发布权限或请求受到限制，请核对登录和仓库权限。")
            raise GitError("GitHub 请求失败，请检查网络和权限后重试。")
        if method == "DELETE" and not stdout.strip():
            # GitHub returns an empty 204 response when deleting a release asset.
            return None
        try:
            return json.loads(stdout.decode("utf-8"))
        except (ValueError, UnicodeError) as error:
            raise GitError("无法解析 GitHub 发布响应，请重新检查。") from error

    def authentication(self) -> str:
        self.check_tools("auth")
        code, _stdout, _stderr = self._run(["auth", "status", "--hostname", "github.com"])
        if code:
            raise GitError("尚未登录 GitHub 或授权已失效，请点击“登录 GitHub”。")
        user = self._api("GET", "user")
        if not isinstance(user, dict) or not isinstance(user.get("login"), str):
            raise GitError("无法确认 GitHub 登录账号。")
        return user["login"]

    def login(self) -> str:
        self.check_tools("login")
        terminal = software_release_terminal_command()
        if not terminal:
            raise GitError("找不到桌面终端。请安装桌面终端（如 gnome-terminal）后重试登录。\n"
                           "也可在终端运行 gh auth login --hostname github.com --web --git-protocol ssh --skip-ssh-key，再点击检查登录。\n\n"
                           + GITHUB_CLI_INSTALL_HELP)
        command = terminal + [self.executable, "auth", "login", "--hostname", "github.com",
                              "--web", "--git-protocol", "ssh", "--skip-ssh-key"]
        self._run(command, timeout=900, raw_command=True)
        return self.authentication()

    def preview_repository_creation(self, private: bool = False) -> SoftwareReleaseRepositoryCreationPlan:
        if type(private) is not bool:
            raise GitError("请选择公开或私有仓库。")
        self.progress("检查 GitHub 登录和目标仓库…", 0.1)
        account = self.authentication()
        self.check_tools("create")
        if self._api("GET", self.api_path, missing=True) is not None:
            raise GitError(f"目标仓库 {self.repository} 已存在，无需创建。\n"
                           "请核对当前账号的发布权限，然后点击“检查并发布”。\n"
                           f"https://github.com/{self.repository}")
        return SoftwareReleaseRepositoryCreationPlan(self.repository, account, private)

    def create_repository(self, plan: SoftwareReleaseRepositoryCreationPlan) -> SoftwareReleaseRepositoryCreationResult:
        if self.repository != plan.repository:
            raise GitError("确认后目标仓库发生变化，请重新检查并确认。")
        current = self.preview_repository_creation(plan.private)
        if current != plan:
            raise GitError("确认后 GitHub 登录账号发生变化，请重新检查并确认。")
        if self.cancel.is_set():
            raise UpdateCancelled("创建已取消，尚未发送仓库创建请求。")
        self.progress("创建 GitHub 发行仓库…", 0.4)
        request_error = ""
        try:
            code, _stdout, _stderr = self._run(
                ["repo", "create", plan.repository, "--private" if plan.private else "--public"])
            if code:
                owner = plan.repository.split("/", 1)[0]
                request_error = (f"仓库创建命令未正常结束。请确认账号 {plan.account} 有权在 {owner} 下创建仓库，"
                                 "并检查网络和仓库名是否被占用。")
                if owner.lower() != plan.account.lower():
                    request_error += "个人仓库请使用当前登录账号，组织仓库需要组织授权。"
        except UpdateCancelled:
            request_error = "创建操作已取消。"
        except Exception as error:
            request_error = f"创建请求未正常完成：{error}"
        # The create request may already have succeeded even when it was cancelled.
        # Reconcile with a fresh cancellation event and never repeat the request.
        self.progress("核实发行仓库创建结果…", 0.8)
        verifier = SoftwareReleasePublisher(plan.repository)
        try:
            target = verifier._target(False)
        except Exception as error:
            message = ("创建结果待确认。" + (request_error or "GitHub 已返回成功，但尚未核实目标仓库。")
                       + f"\n{error}\n已创建的仓库会保留，请先打开网页核对。")
            return SoftwareReleaseRepositoryCreationResult(plan, None, message)
        if target.private != plan.private:
            actual = "私有" if target.private else "公开"
            expected = "私有" if plan.private else "公开"
            return SoftwareReleaseRepositoryCreationResult(
                plan, None, f"已确认目标仓库存在，但实际为{actual}，与确认的{expected}设置不一致。"
                "请打开网页核对仓库和权限，再重新检查发布。")
        message = (request_error + "\n已确认目标仓库存在且可发布，请核对后点击“检查并发布”。"
                   if request_error else "发行仓库已创建。请点击“检查并发布”继续，随后会确认 README 初始化、标签和发行信息。")
        self.progress("已确认发行仓库", 1.0)
        return SoftwareReleaseRepositoryCreationResult(plan, target, message)

    @staticmethod
    def _asset(record) -> SoftwareReleaseAsset:
        if (not isinstance(record, dict) or type(record.get("id")) is not int or record["id"] <= 0
                or type(record.get("size")) is not int or record["size"] < 0
                or not isinstance(record.get("name"), str) or not record["name"]
                or not isinstance(record.get("state"), str)
                or not isinstance(record.get("updated_at", ""), str)
                or (record.get("digest") is not None and not isinstance(record["digest"], str))):
            raise GitError("GitHub 附件数据无效，已停止发布。")
        return SoftwareReleaseAsset(record["id"], record["name"], record["size"], record.get("digest") or "",
                                    record.get("updated_at", ""), record["state"])

    def _state(self, record) -> SoftwareReleaseState:
        if (not isinstance(record, dict) or type(record.get("id")) is not int or record["id"] <= 0
                or type(record.get("draft")) is not bool or type(record.get("prerelease")) is not bool
                or not isinstance(record.get("tag_name"), str) or not record["tag_name"]
                or not isinstance(record.get("assets"), list)
                or not isinstance(record.get("updated_at", ""), str)
                or any(record.get(key) is not None and not isinstance(record[key], str) for key in ("name", "body"))):
            raise GitError("GitHub 发行或附件数据无效，已停止发布。")
        assets = tuple(sorted((self._asset(item) for item in record["assets"]),
                              key=lambda item: (item.name, item.asset_id)))
        if len({item.asset_id for item in assets}) != len(assets):
            raise GitError("GitHub 发行包含重复附件 ID，已停止发布。")
        return SoftwareReleaseState(record["id"], record["tag_name"], record["draft"], record["prerelease"],
                                    record.get("name") or "", record.get("body") or "",
                                    record.get("updated_at", ""), assets, self.repository)

    def _upload_asset(self, state: SoftwareReleaseState, path: Path) -> SoftwareReleaseAsset:
        endpoint = (f"https://uploads.github.com/{self.api_path}/releases/{state.release_id}/assets"
                    + "?name=" + quote(path.name, safe=""))
        code, stdout, _stderr = self._run(
            ["api", "--hostname", "github.com", "--method", "POST", endpoint,
             "--header", "Accept: application/vnd.github+json",
             "--header", "Content-Type: application/octet-stream", "--input", str(path)], timeout=900)
        if code:
            raise GitError("附件上传失败，已完成的远程发行修改会保留。")
        try:
            asset = self._asset(json.loads(stdout.decode("utf-8")))
        except (ValueError, UnicodeError) as error:
            raise GitError("无法解析附件上传结果，请打开 Release 核对。") from error
        if asset.name != path.name:
            raise GitError(f"GitHub 返回的附件名称与原名不一致：预期 {path.name!r}，实际 {asset.name!r}。")
        if asset.state != "uploaded" or asset.size != path.stat().st_size:
            raise GitError("附件上传结果的状态或大小不一致。")
        return asset

    def _find(self, tag: str) -> Optional[SoftwareReleaseState]:
        matches = []
        for page in range(1, 101):
            records = self._api("GET", f"{self.api_path}/releases?per_page=100&page={page}")
            if not isinstance(records, list):
                raise GitError("无法读取 GitHub 发行列表。")
            if any(not isinstance(record, dict) for record in records):
                raise GitError("GitHub 发行列表包含无效记录。")
            states = [self._state(record) for record in records]
            matches.extend(state for state in states if state.tag == tag)
            if len(records) < 100:
                break
        else:
            raise GitError("发行记录过多，无法完成唯一性检查。")
        if len(matches) > 1:
            raise GitError("同版本有多份发行记录，请到 GitHub 网页处理后重试。\n" + self.web_url)
        return matches[0] if matches else None

    def _tag(self, tag: str) -> Tuple[str, str]:
        record = self._api("GET", f"{self.api_path}/git/ref/tags/{quote(tag, safe='')}", missing=True)
        if record is None:
            return "", ""
        try:
            original = record["object"]["sha"]
            obj = record["object"]
            for _level in range(16):
                if not re.fullmatch(r"[0-9a-f]{40,64}", obj["sha"]):
                    raise ValueError("oid")
                if obj["type"] == "commit":
                    return original, obj["sha"]
                if obj["type"] != "tag":
                    raise ValueError("tag")
                obj = self._api("GET", f"{self.api_path}/git/tags/{obj['sha']}")["object"]
        except (KeyError, TypeError, ValueError) as error:
            raise GitError("远程标签未指向有效代码提交。") from error
        raise GitError("远程标签嵌套过深。")

    def _latest(self) -> Optional[SoftwareReleaseState]:
        record = self._api("GET", self.api_path + "/releases/latest", missing=True)
        return self._state(record) if record is not None else None

    def _target(self, needs_branch: bool) -> SoftwareReleaseTarget:
        record = self._api("GET", self.api_path)
        try:
            if (type(record["id"]) is not int or record["id"] <= 0
                    or record["full_name"].lower() != self.repository.lower()
                    or type(record["private"]) is not bool
                    or not isinstance(record["default_branch"], str) or not record["default_branch"]):
                raise ValueError("repository")
            permissions = record.get("permissions")
            if (not isinstance(permissions, dict) or type(permissions.get("push")) is not bool
                    or any(key in record and type(record[key]) is not bool for key in ("archived", "disabled"))):
                raise ValueError("permissions")
            if (record.get("archived") or record.get("disabled") or not permissions["push"]):
                raise GitError("当前 GitHub 账号没有该仓库的发布权限，或仓库已归档／禁用。")
            # Asset URLs use GitHub's canonical spelling even for case-insensitive input.
            self.repository = record["full_name"]
            branch, oid = record["default_branch"], ""
            if needs_branch:
                ref = self._api("GET", f"{self.api_path}/git/ref/heads/{quote(branch, safe='')}", missing=True)
                if ref is None:
                    branches = self._api("GET", self.api_path + "/branches?per_page=1")
                    if branches != []:
                        raise GitError("默认分支不可用且目标不是空仓库，请先在 GitHub 修复默认分支。")
                else:
                    if ref["object"]["type"] != "commit":
                        raise ValueError("branch")
                    oid = ref["object"]["sha"]
                    if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40,64}", oid):
                        raise ValueError("oid")
            return SoftwareReleaseTarget(self.repository, record["id"], record["private"], branch, oid)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise GitError("GitHub 目标仓库信息无效，已停止发布。") from error

    @staticmethod
    def _verify_package(batch: SoftwareReleaseBatch) -> None:
        for package in batch.packages:
            expected_checksum = f"{package.sha256}  {package.path.name}\n".encode("utf-8")
            if (package.path.stat().st_size != package.size
                    or _release_file_hash(package.path) != package.sha256
                    or _release_file_hash(package.checksum_path) != hashlib.sha256(expected_checksum).hexdigest()):
                raise GitError("准备的发布附件发生变化，请重新选择 deb。")

    def _verify_assets(self, state: SoftwareReleaseState, batch: SoftwareReleaseBatch, complete=False) -> None:
        files = {path.name: path for path in batch.assets}
        names = [asset.name for asset in state.assets]
        if len(set(names)) != len(names) or set(names) - set(files) or (complete and set(names) != set(files)):
            raise GitError("Release 附件不完整、重复或有额外附件，请到网页处理后重试。\n" + state.url)
        for asset in state.assets:
            path = files[asset.name]
            expected = _release_file_hash(path)
            if asset.state != "uploaded" or asset.size != path.stat().st_size:
                raise GitError("同名附件未上传完成或内容不一致，请到网页处理。\n" + state.url)
            if asset.digest:
                actual = asset.digest
            else:
                with tempfile.TemporaryFile() as output:
                    code, _stdout, _stderr = self._run(
                        ["api", "--hostname", "github.com", "--method", "GET",
                         f"{self.api_path}/releases/assets/{asset.asset_id}",
                         "--header", "Accept: application/octet-stream"], output=output, timeout=900)
                    if code or output.tell() != asset.size:
                        raise GitError("无法校验 Release 中的附件，请重试。")
                    output.seek(0)
                    digest = hashlib.sha256()
                    for block in iter(lambda: output.read(1024 * 1024), b""):
                        digest.update(block)
                    actual = "sha256:" + digest.hexdigest()
            if actual != "sha256:" + expected:
                raise GitError("同名附件内容不一致，请到网页处理。\n" + state.url)

    def preview(self, batch: SoftwareReleaseBatch, title: str, notes: str) -> SoftwareReleasePlan:
        if isinstance(batch, SoftwareReleasePackage):
            batch = SoftwareReleaseBatch((batch,))
        title, notes = title.strip(), notes.strip()
        if not title or not notes or len(title) > 256 or len(notes.encode("utf-8")) > 100000:
            raise GitError("请填写发行标题（最多 256 字符）和更新说明（最多 100 KB）。")
        self.progress("检查 GitHub 登录和发布权限…", 0.05)
        self.authentication()
        self.check_tools("publish")
        self._verify_package(batch)
        tag_oid, commit_oid = self._tag(batch.tag)
        target = self._target(needs_branch=not tag_oid)
        existing_release = self._find(batch.tag)
        if existing_release is not None and not tag_oid:
            raise GitError("已有 Release 对应的 Git 标签不存在，无法安全覆盖。\n" + existing_release.url)
        latest = self._latest()
        make_latest = True
        if latest is not None:
            newer_than_latest = (latest.tag.startswith("v")
                                 and application_version_is_newer(batch.version, latest.tag[1:]))
            if not latest.tag.startswith("v") or (existing_release is None and not newer_than_latest):
                raise GitError("正式新版必须高于 GitHub 当前最新正式发行版。")
            if existing_release is not None and existing_release.release_id != latest.release_id:
                make_latest = newer_than_latest
        return SoftwareReleasePlan(batch, target, title, notes, tag_oid, commit_oid,
                                   existing_release, latest, make_latest)

    def _unchanged(self, expected: SoftwareReleaseState) -> SoftwareReleaseState:
        current = self._find(expected.tag)
        if current != expected:
            raise GitError("确认后 Release 或附件发生变化，请重新检查。")
        return current

    @staticmethod
    def _replacement_is_latest(plan: SoftwareReleasePlan) -> bool:
        return bool(plan.existing_release and plan.latest
                    and plan.existing_release.release_id == plan.latest.release_id)

    def _assert_release_snapshot(self, plan: SoftwareReleasePlan,
                                 expected: SoftwareReleaseState) -> SoftwareReleaseState:
        self._assert_target(plan.target)
        current = self._unchanged(expected)
        if self._tag(plan.batch.tag) != (plan.tag_oid, plan.commit_oid):
            raise GitError("确认后远程标签发生变化，请重新检查。")
        latest = self._latest()
        expected_latest = current if self._replacement_is_latest(plan) else plan.latest
        if latest != expected_latest:
            raise GitError("确认后最新正式发行版发生变化，请重新检查。")
        return current

    def _expected_latest_after_publish(self, plan: SoftwareReleasePlan,
                                       state: SoftwareReleaseState) -> Optional[SoftwareReleaseState]:
        if plan.make_latest:
            return state
        return plan.latest

    def _make_latest_value(self, plan: SoftwareReleasePlan) -> str:
        return "true" if plan.make_latest else "false"

    def _delete_asset(self, asset: SoftwareReleaseAsset) -> None:
        self._api("DELETE", f"{self.api_path}/releases/assets/{asset.asset_id}")

    def _assert_target(self, target: SoftwareReleaseTarget, needs_branch: bool = False) -> None:
        expected = target if needs_branch else replace(target, branch_oid="")
        if self._target(needs_branch) != expected:
            raise GitError("目标仓库、可见性或默认分支发生变化，请重新检查。")

    def _initialize(self, target: SoftwareReleaseTarget) -> str:
        self._assert_target(target, needs_branch=True)
        content = (f"# {self.repository.split('/')[-1]}\n\n"
                   "此仓库用于分发软件安装包。请从 Releases 下载对应版本和架构的附件，"
                   "并使用配套 SHA-256 文件校验。\n")
        record = self._api("PUT", self.api_path + "/contents/README.md", {
            "message": "Initialize software release repository",
            "branch": target.default_branch,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        })
        try:
            commit = record["commit"]
            oid = commit["sha"]
            if (not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40,64}", oid)
                    or commit["parents"] != []):
                raise ValueError("initial commit")
        except (KeyError, TypeError, ValueError) as error:
            raise GitError("初始化响应不符合空仓库预期；可能存在并发修改，请打开目标仓库核对。") from error
        if self._target(True) != replace(target, branch_oid=oid):
            raise GitError("初始化后目标仓库或默认分支发生变化，请重新检查。")
        return oid

    def _verify_public_release(self, plan: SoftwareReleasePlan, state: SoftwareReleaseState) -> None:
        releases_path = self.api_path + "/releases"
        if plan.existing_release is not None:
            releases_path += "/tags/" + quote(plan.batch.tag, safe="")
        else:
            releases_path += "/latest"
        url = f"https://api.github.com/{releases_path}"

        class ReleaseRedirectHandler(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                if newurl != url:
                    raise GitError("匿名发行检查被重定向到其他地址，已停止核实。")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        request = Request(url, headers={"User-Agent": f"{APPLICATION_PACKAGE}/{APP_VERSION}",
                                        "Accept": "application/vnd.github+json"})
        with build_opener(ReleaseRedirectHandler()).open(request, timeout=UPDATE_TIMEOUT) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise GitError("匿名发行信息过大。")
        try:
            record = json.loads(raw.decode("utf-8"))
            if self._state(record) != state:
                raise GitError("匿名发行接口尚未显示确认的 Release。")
            files = {path.name: path for path in plan.batch.assets}
            for asset in record["assets"]:
                expected_url = (f"https://github.com/{self.repository}/releases/download/"
                                f"{quote(plan.batch.tag, safe='')}/{quote(asset['name'], safe='')}")
                if (asset.get("browser_download_url") != expected_url
                        or asset["size"] != files[asset["name"]].stat().st_size):
                    raise GitError("匿名更新接口的附件地址或大小不符合预期。")
        except (ValueError, UnicodeError, KeyError, TypeError) as error:
            raise GitError("匿名发行信息无效。") from error

    def publish(self, plan: SoftwareReleasePlan) -> SoftwareReleaseResult:
        batch = plan.batch
        current = plan.existing_release
        public_request = False
        destructive_started = False
        stage = "重新检查发布确认"
        prepared = []
        tag_oid, commit_oid = plan.tag_oid, plan.commit_oid
        try:
            if (plan.target.repository.lower() != self.repository.lower()
                    or self.preview(batch, plan.title, plan.notes) != plan):
                raise GitError("确认后目标、标签、Release 或最新发行版发生变化，请重新检查。")
            if not tag_oid:
                commit_oid = plan.target.branch_oid
                if not commit_oid:
                    stage = "初始化发行仓库"
                    self.progress(stage, 0.08)
                    commit_oid = self._initialize(plan.target)
                    prepared.append("已创建发行 README 和初始提交 " + commit_oid)
                stage = "创建版本标签"
                self.progress(stage, 0.12)
                self._assert_target(replace(plan.target, branch_oid=commit_oid), needs_branch=True)
                self._api("POST", self.api_path + "/git/refs",
                          {"ref": "refs/tags/" + batch.tag, "sha": commit_oid})
                prepared.append("已创建标签 " + batch.tag)
                tag_oid = commit_oid
                if self._tag(batch.tag) != (tag_oid, commit_oid):
                    raise GitError("新建标签与确认提交不一致，请重新检查。")
            self._assert_target(plan.target)
            if current is None:
                stage = "创建草稿"
                self.progress(stage, 0.15)
                notes_path = batch.packages[0].path.parent / "release-notes.md"
                notes_path.write_text(plan.notes, encoding="utf-8")
                code, _stdout, _stderr = self._run(
                    ["release", "create", batch.tag, "--repo", "github.com/" + self.repository,
                     "--verify-tag", "--draft", "--title", plan.title, "--notes-file", str(notes_path)])
                if code:
                    raise GitError("创建草稿失败，请重新检查 GitHub 状态。")
                current = self._find(batch.tag)
                if current is None or not current.draft:
                    raise GitError("未确认新草稿创建成功。")
                if current.title != plan.title or current.notes != plan.notes or current.prerelease or current.assets:
                    raise GitError("新草稿与确认信息不一致，请重新检查。")
            else:
                stage = "删除已有 Release 附件"
                old_assets = current.assets
                for position, asset in enumerate(old_assets):
                    self._verify_package(batch)
                    current = self._assert_release_snapshot(plan, current)
                    if asset not in current.assets:
                        raise GitError("确认后旧附件发生变化，请重新检查。")
                    stage = f"删除旧附件 {position + 1}/{len(old_assets)}：{asset.name}"
                    self.progress(stage, 0.2 + position * 0.08 / max(1, len(old_assets)))
                    destructive_started = True
                    self._delete_asset(asset)
                    fresh = self._find(batch.tag)
                    expected_assets = tuple(item for item in current.assets if item.asset_id != asset.asset_id)
                    if (fresh is None or fresh.release_id != current.release_id or fresh.tag != batch.tag
                            or fresh.draft != current.draft or fresh.prerelease != current.prerelease
                            or fresh.title != current.title or fresh.notes != current.notes
                            or fresh.assets != expected_assets):
                        raise GitError("删除附件后 Release 状态与预期不一致，请打开网页核对。")
                    current = fresh

            def recheck_before_mutation():
                nonlocal current
                if plan.existing_release is not None:
                    current = self._assert_release_snapshot(plan, current)
                else:
                    self._assert_target(plan.target)
                    current = self._unchanged(current)
                    if (self._tag(batch.tag) != (tag_oid, commit_oid)
                            or self._latest() != plan.latest):
                        raise GitError("上传期间远程标签或最新发行版发生变化，请重新检查。")

            for position, path in enumerate(batch.assets):
                self._verify_package(batch)
                recheck_before_mutation()
                fraction = 0.3 + position * 0.5 / len(batch.assets)
                stage = f"上传附件 {position + 1}/{len(batch.assets)}：{path.name}"
                self.progress(stage, fraction)
                destructive_started = True
                uploaded = self._upload_asset(current, path)
                fresh = self._find(batch.tag)
                if (fresh is None or fresh.release_id != current.release_id or fresh.tag != batch.tag
                        or fresh.draft != current.draft or fresh.prerelease != current.prerelease
                        or fresh.title != current.title or fresh.notes != current.notes
                        or tuple(asset for asset in fresh.assets
                                 if asset.asset_id != uploaded.asset_id) != current.assets):
                    raise GitError("上传期间 Release 发生其他变化，请重新检查。")
                if not any((asset.asset_id, asset.name, asset.size, asset.state)
                           == (uploaded.asset_id, uploaded.name, uploaded.size, uploaded.state) for asset in fresh.assets):
                    raise GitError("Release 附件与上传返回结果不一致，请打开网页核对。")
                self._verify_assets(fresh, batch)
                current = fresh
            stage = "校验完整 Release 附件"
            self.progress(stage, 0.85)
            recheck_before_mutation()
            self._verify_package(batch)
            self._verify_assets(current, batch, complete=True)
            if self._target(False) != replace(plan.target, branch_oid=""):
                raise GitError("上传期间目标仓库或可见性发生变化，请重新检查。")
            if plan.existing_release is None:
                if self._tag(batch.tag) != (tag_oid, commit_oid) or self._latest() != plan.latest:
                    raise GitError("上传期间远程标签或最新发行版发生变化，请重新检查。")
            else:
                current = self._assert_release_snapshot(plan, current)
            if self.cancel.is_set():
                raise UpdateCancelled("发布已取消。")
            stage = "发布正式 Release"
            self.progress(stage, 0.95)
            public_request = True
            self._api("PATCH", f"{self.api_path}/releases/{current.release_id}",
                      {"draft": False, "prerelease": False, "name": plan.title, "body": plan.notes,
                       "make_latest": self._make_latest_value(plan)})
        except Exception as error:
            if not public_request:
                state_confirmed = bool(current)
                if destructive_started and current is not None:
                    old_cancel = self.cancel
                    self.cancel = threading.Event()
                    try:
                        observed = self._find(batch.tag)
                        if observed is not None and observed.release_id == current.release_id:
                            current = observed
                            state_confirmed = True
                        else:
                            state_confirmed = False
                    except Exception:
                        state_confirmed = False
                    finally:
                        self.cancel = old_cancel
                known_assets = "、".join(asset.name for asset in current.assets) if current else "无法确认"
                release_url = current.url if current else self.web_url
                if plan.existing_release is not None:
                    remaining = f"\n最后确认剩余附件：{known_assets or '无'}。" if state_confirmed else "\n当前远程附件状态无法确认。"
                    raise GitError(f"{error}\n已执行到：{stage}。{remaining}\n"
                                   "已有 Release 可能已部分替换；打开网页核对后可再次检查并发布。\n"
                                   f"{release_url}") from error
                raise GitError(f"{error}\n已执行到：{stage}。\n已确认的附件：{known_assets or '无'}。\n"
                               + "\n".join(prepared) + "\n初始化、标签和草稿若已创建将保留；"
                               f"打开网页核对后可继续同版本草稿：{release_url}") from error
        # Once the publish request has been sent, never retry it. Cancellation
        # cannot determine its outcome, so reconcile using fresh read requests.
        old_cancel = self.cancel
        self.cancel = threading.Event()
        url = self.web_url + "/tag/" + quote(batch.tag, safe="")
        state = None
        try:
            state = self._find(batch.tag)
            if state is not None:
                url = state.url
            if (state is None or state.draft or state.prerelease or state.release_id != current.release_id
                    or state.title != plan.title or state.notes != plan.notes):
                raise GitError("尚未确认正式发行状态。")
            self._verify_assets(state, batch, complete=True)
            latest = self._latest()
            if (latest != self._expected_latest_after_publish(plan, state)
                    or self._tag(batch.tag) != (tag_oid, commit_oid)
                    or self._target(False) != replace(plan.target, branch_oid="")):
                raise GitError("正式发行状态、latest 指针或标签尚未确认。")
            if not plan.target.private:
                self._verify_public_release(plan, state)
            self.progress("发布完成", 1.0)
            visibility = ("私有仓库已通过授权核实；升级客户端下载也需要 GitHub 授权。" if plan.target.private
                          else "匿名更新接口已确认。")
            return SoftwareReleaseResult(url, True, "正式 Release 已发布，全部附件已校验。" + visibility)
        except Exception as error:
            observed = state or current
            if observed is not None:
                url = observed.url
            known_assets = "、".join(asset.name for asset in observed.assets) if observed else "无法确认"
            return SoftwareReleaseResult(
                url, False, f"发布结果待确认：{error}\n已执行到：{stage}。\n"
                f"最后确认的附件：{known_assets or '无'}。请先打开 Release 核对，不要重复发布。")
        finally:
            self.cancel = old_cancel


def window_settings(config_file: Optional[Path] = None) -> Tuple[int, int, bool]:
    """Read the last normal main-window size and maximized state."""
    parser = _read_settings(config_file or settings_file_path())
    try:
        width = parser.getint("window", "width")
        height = parser.getint("window", "height")
        if not (0 < width <= 32767 and 0 < height <= 32767):
            raise ValueError("invalid window size")
    except (ValueError, configparser.Error):
        return (*DEFAULT_WINDOW_SIZE, False)
    try:
        maximized = parser.getboolean("window", "maximized", fallback=False)
    except (ValueError, configparser.Error):
        maximized = False
    return width, height, maximized


def save_window_settings(
    width: int, height: int, maximized: bool, config_file: Optional[Path] = None,
) -> None:
    """Persist main-window geometry without replacing other settings sections."""
    config_file = config_file or settings_file_path()
    parser = _read_settings(config_file, strict=True)
    if not parser.has_section("window"):
        parser.add_section("window")
    parser.set("window", "width", str(width))
    parser.set("window", "height", str(height))
    parser.set("window", "maximized", "true" if maximized else "false")
    _save_settings(parser, config_file)


def validate_github_account(value: str) -> str:
    """Validate a GitHub user or organization name used in SSH examples."""
    value = value.strip()
    if not value:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", value):
        raise GitError("GitHub 账号或组织名只能包含字母、数字和连字符，且长度不超过 39 个字符。")
    return value


def git_default_settings(
    config_file: Optional[Path] = None,
) -> Tuple[str, str, str]:
    """Return the saved GitHub account, default name, and default email."""
    parser = _read_settings(config_file or settings_file_path())
    account = parser.get(GIT_DEFAULTS_SECTION, "github_account", fallback="").strip()
    try:
        account = validate_github_account(account)
    except GitError:
        account = ""
    name = parser.get(GIT_DEFAULTS_SECTION, "user_name", fallback="").strip()
    email = parser.get(GIT_DEFAULTS_SECTION, "user_email", fallback="").strip()
    if any(ord(char) < 32 for char in name + email):
        name = ""
        email = ""
    return account, name, email


def save_git_default_settings(
    account: str,
    name: str,
    email: str,
    config_file: Optional[Path] = None,
) -> Tuple[str, str, str]:
    """Persist application-level Git defaults while preserving other settings."""
    config_file = config_file or settings_file_path()
    account = validate_github_account(account)
    name = name.strip()
    email = email.strip()
    if any(ord(char) < 32 for char in name + email):
        raise GitError("默认提交姓名和邮箱不能包含换行或控制字符。")
    parser = _read_settings(config_file, strict=True)
    parser[GIT_DEFAULTS_SECTION] = {
        "github_account": account,
        "user_name": name,
        "user_email": email,
    }
    _save_settings(parser, config_file)
    return account, name, email


def _effective_git_config_value(
    key: str, repository: Optional["GitRepository"] = None,
) -> str:
    if repository is not None:
        return repository.run(["config", key], check=False).strip()
    try:
        result = subprocess.run(
            ["git", "config", "--get", key],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def effective_git_identity(
    repository: Optional["GitRepository"] = None,
    config_file: Optional[Path] = None,
) -> Tuple[str, str]:
    """Resolve defaults first, then Git's effective identity and local fallback."""
    _account, configured_name, configured_email = git_default_settings(config_file)
    name = configured_name or _effective_git_config_value("user.name", repository)
    email = configured_email or _effective_git_config_value("user.email", repository)
    user = os.environ.get("USER", "user")
    return name or os.environ.get("USER", "Local User"), email or f"{user}@localhost"


def git_account_identity(
    repository: Optional["GitRepository"],
    config_file: Optional[Path] = None,
) -> Tuple[str, str]:
    """Resolve identity fields shown in the Git account dialog."""
    if repository is None:
        return effective_git_identity(config_file=config_file)
    _account, default_name, default_email = git_default_settings(config_file)
    name = default_name or repository.run(["config", "user.name"], check=False).strip()
    email = default_email or repository.run(["config", "user.email"], check=False).strip()
    return name, email


def github_ssh_example(account: str, repository_name: str) -> str:
    account = validate_github_account(account) or GITHUB_ACCOUNT_PLACEHOLDER
    return f"git@github.com:{account}/{repository_name}.git"


def validate_git_provider(value: str) -> str:
    value = value.strip().lower()
    if value not in (GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB):
        raise GitError("Git 服务商无效，请选择 GitHub 或 GitLab。")
    return value


def validate_gitlab_host(value: str) -> str:
    value = value.strip()
    if not value:
        return GITLAB_DEFAULT_HOST
    candidate = value if "://" in value else "https://" + value
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        raise GitError("GitLab 实例地址无效，请填写 HTTPS 主机地址。") from None
    hostname = parsed.hostname or ""
    if (parsed.scheme != "https" or not hostname
            or not re.fullmatch(r"[A-Za-z0-9.-]+", hostname)
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/") or (port is not None and not 1 <= port <= 65535)):
        raise GitError("GitLab 实例地址只接受 HTTPS 主机地址，不含路径、账号或查询参数。")
    authority = hostname.lower() + (f":{port}" if port else "")
    return "https://" + authority


def remote_host_and_path(remote_url: str) -> Optional[Tuple[str, str]]:
    try:
        remote_url = validate_remote_url(remote_url, allow_https=True)
        if "://" in remote_url:
            parsed = urlsplit(remote_url)
            if parsed.scheme not in ("https", "ssh"):
                return None
            host, path = parsed.hostname or "", parsed.path
        else:
            match = re.fullmatch(r"[^@/:\s]+@([^:/\s]+):(.+)", remote_url)
            if not match:
                return None
            host, path = match.groups()
    except (GitError, ValueError):
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if (not host or not parts or len(parts) < 2 or any(
            not part or part in (".", "..") or any(ord(char) < 32 for char in part)
            for part in parts)):
        return None
    return host.lower(), path


def infer_git_provider(remote_url: str) -> Optional[str]:
    coordinates = remote_host_and_path(remote_url)
    if not coordinates:
        return None
    host, _path = coordinates
    if host == "github.com":
        return GIT_PROVIDER_GITHUB
    if host == "gitlab.com":
        return GIT_PROVIDER_GITLAB
    return None


def provider_for_remote(
    remote_url: str, gitlab_host: str = GITLAB_DEFAULT_HOST,
) -> Optional[str]:
    provider = infer_git_provider(remote_url)
    if provider is not None:
        return provider
    coordinates = remote_host_and_path(remote_url)
    if not coordinates:
        return None
    configured_host = urlsplit(validate_gitlab_host(gitlab_host)).hostname
    return GIT_PROVIDER_GITLAB if coordinates[0] == configured_host else None


def provider_ssh_example(
    provider: str, repository_name: str, account: str = "", gitlab_host: str = GITLAB_DEFAULT_HOST,
) -> str:
    provider = validate_git_provider(provider)
    if provider == GIT_PROVIDER_GITHUB:
        return github_ssh_example(account, repository_name)
    host = urlsplit(validate_gitlab_host(gitlab_host)).hostname
    return f"git@{host}:{GITLAB_NAMESPACE_PLACEHOLDER}/{repository_name}.git"


def provider_suggested_ssh_remote(
    remote_url: str, provider: str, gitlab_host: str = GITLAB_DEFAULT_HOST,
) -> str:
    provider = validate_git_provider(provider)
    try:
        return validate_remote_url(remote_url)
    except (GitError, ValueError):
        coordinates = remote_host_and_path(remote_url)
        if not coordinates:
            return ""
        host, path = coordinates
        expected_host = "github.com" if provider == GIT_PROVIDER_GITHUB else urlsplit(
            validate_gitlab_host(gitlab_host)
        ).hostname
        if host != expected_host:
            return ""
        if provider == GIT_PROVIDER_GITHUB:
            github_coordinates = github_repository_coordinates(remote_url)
            if not github_coordinates:
                return ""
        return f"git@{host}:{path}.git"


def provider_repository_creation_url(
    provider: str, remote_url: str, workspace_name: str,
    gitlab_host: str = GITLAB_DEFAULT_HOST,
) -> str:
    provider = validate_git_provider(provider)
    if provider == GIT_PROVIDER_GITHUB:
        return github_repository_creation_url(remote_url, workspace_name)
    host = urlsplit(validate_gitlab_host(gitlab_host)).netloc
    return f"https://{host}/projects/new"


def provider_ssh_key_url(provider: str, gitlab_host: str = GITLAB_DEFAULT_HOST) -> str:
    provider = validate_git_provider(provider)
    if provider == GIT_PROVIDER_GITHUB:
        return "https://github.com/settings/ssh/new"
    return validate_gitlab_host(gitlab_host) + "/-/user_settings/ssh_keys"


def recent_workspaces(config_file: Optional[Path] = None) -> List[Path]:
    config_file = config_file or settings_file_path()
    parser = _read_settings(config_file)
    raw_paths = parser.get("recent_workspaces", "paths", fallback="[]")
    try:
        values = json.loads(raw_paths)
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []

    paths = []
    seen = set()
    for value in values:
        if not isinstance(value, str) or not value:
            continue
        path = Path(value).expanduser().resolve()
        key = str(path)
        if key in seen or not path.is_dir():
            continue
        seen.add(key)
        paths.append(path)
        if len(paths) == RECENT_WORKSPACE_LIMIT:
            break
    return paths


def save_workspace_history(
    path: Path, config_file: Optional[Path] = None
) -> List[Path]:
    config_file = config_file or settings_file_path()
    resolved = path.expanduser().resolve()
    paths = [resolved]
    paths.extend(candidate for candidate in recent_workspaces(config_file) if candidate != resolved)
    paths = paths[:RECENT_WORKSPACE_LIMIT]

    parser = _read_settings(config_file, strict=True)
    parser["repository"] = {"path": str(resolved)}
    parser["recent_workspaces"] = {
        "paths": json.dumps([str(candidate) for candidate in paths], ensure_ascii=False)
    }
    _save_settings(parser, config_file)
    return paths


def remove_recent_workspace(path: Path, config_file: Optional[Path] = None) -> None:
    config_file = config_file or settings_file_path()
    resolved = path.expanduser().resolve()
    paths = [candidate for candidate in recent_workspaces(config_file) if candidate != resolved]
    parser = _read_settings(config_file, strict=True)
    parser["recent_workspaces"] = {
        "paths": json.dumps([str(candidate) for candidate in paths], ensure_ascii=False)
    }
    _save_settings(parser, config_file)


def clear_recent_workspaces(config_file: Optional[Path] = None) -> None:
    config_file = config_file or settings_file_path()
    parser = _read_settings(config_file, strict=True)
    parser["recent_workspaces"] = {"paths": "[]"}
    _save_settings(parser, config_file)


@dataclass(frozen=True)
class Change:
    status: str
    path: str


@dataclass(frozen=True)
class HistoryEntry:
    commit: str
    short_commit: str
    date: str
    subject: str
    tags: Sequence[str]
    read_only: bool = False
    remark: str = ""

    @property
    def reference(self) -> str:
        return self.tags[0] if self.tags else self.commit


@dataclass(frozen=True)
class OperationLogEntry:
    timestamp: float
    summary: str
    details: str
    level: str = "info"


def run_remote_process(command: Sequence[str], timeout: int, **options):
    with subprocess.Popen(command, start_new_session=True, **options) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def redact_git_output(message: str) -> str:
    return re.sub(r"(https?://)[^/\s@]+@", r"\1[已隐藏账号]@", message)


def github_repository_coordinates(remote_url: str) -> Optional[Tuple[str, str]]:
    try:
        remote_url = validate_remote_url(remote_url, allow_https=True)
    except (GitError, ValueError):
        return None
    if remote_url.startswith("git@github.com:"):
        repository_path = remote_url.split(":", 1)[1]
    else:
        try:
            parsed = urlsplit(remote_url)
        except ValueError:
            return None
        if parsed.hostname != "github.com" or parsed.scheme not in ("https", "ssh"):
            return None
        repository_path = parsed.path
    repository_path = repository_path.strip("/")
    if repository_path.endswith(".git"):
        repository_path = repository_path[:-4]
    parts = repository_path.split("/")
    if len(parts) != 2:
        return None
    owner, repository_name = parts
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository_name) or repository_name in (".", ".."):
        return None
    return owner, repository_name


def workspace_repository_name(workspace_name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", workspace_name)[:100]
    return name if name.strip(".-") else "workspace"


def suggested_ssh_remote(remote_url: str) -> str:
    try:
        return validate_remote_url(remote_url)
    except (GitError, ValueError):
        coordinates = github_repository_coordinates(remote_url)
        return "git@github.com:{}/{}.git".format(*coordinates) if coordinates else ""


def repository_web_url(remote_url: str) -> str:
    remote_url = remote_url.strip()
    if not remote_url:
        raise GitError("请先填写 SSH 仓库地址。")
    try:
        validate_remote_url(remote_url, allow_https=True)
        if "://" in remote_url:
            parsed = urlsplit(remote_url)
            if parsed.scheme not in ("ssh", "https"):
                raise GitError("本地仓库地址没有对应的仓库网页。")
            host = parsed.hostname
            path = parsed.path
        else:
            match = re.fullmatch(r"[^@/:\s]+@([^:/\s]+):(.+)", remote_url)
            if not match:
                raise GitError("无法从该地址识别仓库网页，请检查 SSH 地址。")
            host, path = match.groups()
    except ValueError:
        raise GitError("SSH 仓库地址格式无效，无法打开网页。") from None

    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if (
        not host
        or not re.fullmatch(r"[A-Za-z0-9.-]+", host)
        or not path
        or any(ord(char) < 32 for char in path)
    ):
        raise GitError("无法从该地址识别仓库网页，请检查 SSH 地址。")
    return "https://{}/{}".format(host, quote(path, safe="/-._~"))


def github_repository_creation_url(remote_url: str, workspace_name: str) -> str:
    parameters = {"visibility": "private"}
    if remote_url.strip():
        coordinates = github_repository_coordinates(remote_url)
        if not coordinates:
            raise GitError("此创建入口仅适用于 GitHub。请填写 GitHub 仓库地址，或清空地址后创建。")
        owner, repository_name = coordinates
        parameters["owner"] = owner
    else:
        repository_name = workspace_repository_name(workspace_name)
    parameters["name"] = repository_name
    return "https://github.com/new?" + urlencode(parameters)


def ssh_public_keys(directory: Optional[Path] = None) -> Dict[str, str]:
    directory = directory if directory is not None else Path.home() / ".ssh"
    keys = {}
    for path in sorted(directory.glob("*.pub")):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
                continue
            public_key = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if re.fullmatch(
            r"(?:ssh-(?:ed25519|rsa)|ecdsa-sha2-nistp(?:256|384|521)|"
            r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) "
            r"[A-Za-z0-9+/=]+(?: [^\r\n]*)?",
            public_key,
        ):
            keys[str(path)] = public_key
    return keys


def generate_ssh_key(email: str, passphrase: str = "", directory: Optional[Path] = None) -> Path:
    email = email.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email) or any(ord(char) < 32 for char in email):
        raise GitError("请输入有效的密钥邮箱，例如 name@example.com。")
    if "\0" in passphrase:
        raise GitError("密钥口令不能包含空字符。")
    directory = directory if directory is not None else Path.home() / ".ssh"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".cvm-key-", dir=str(directory)) as temporary:
            private = Path(temporary) / "id_ed25519"
            public = private.with_suffix(".pub")
            result = run_remote_process(
                ["ssh-keygen", "-q", "-t", "ed25519", "-C", email,
                 "-N", passphrase, "-f", str(private)],
                timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            )
            if result.returncode != 0:
                raise GitError(result.stderr.strip() or "SSH 密钥生成失败。")
            if str(public) not in ssh_public_keys(Path(temporary)):
                raise GitError("ssh-keygen 未生成有效的 .pub 公钥，请检查 OpenSSH 安装。")
            # Publish both files without replacing any existing file, including symlinks.
            for index in range(1000):
                name = "id_ed25519" if index == 0 else f"id_ed25519_cvm_{index}"
                destination = directory / name
                public_destination = directory / (name + ".pub")
                if os.path.lexists(public_destination):
                    continue
                try:
                    os.link(private, destination)
                except FileExistsError:
                    continue
                try:
                    os.link(public, public_destination)
                except FileExistsError:
                    destination.unlink()
                    continue
                except OSError:
                    destination.unlink()
                    raise
                return destination
            raise GitError("没有可用的密钥文件名，请整理 ~/.ssh 中的密钥后重试。")
    except subprocess.TimeoutExpired:
        raise GitError("生成 SSH 密钥超过 30 秒，请稍后重试。") from None
    except FileNotFoundError:
        raise GitError("无法运行 ssh-keygen，请先安装 openssh-client。") from None
    except OSError as error:
        raise GitError(f"无法保存 SSH 密钥：{error}") from error


def validate_remote_url(value: str, *, allow_https: bool = False) -> str:
    value = value.strip()
    if not value or value.startswith("-") or any(ord(char) < 32 for char in value):
        raise GitError("请填写有效的远程仓库地址。")
    if "://" in value:
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise GitError("远程仓库地址格式无效。") from None
        allowed_schemes = ("ssh", "file", "https") if allow_https else ("ssh", "file")
        if parsed.scheme not in allowed_schemes:
            raise GitError("远程同步仅支持 SSH，请填写 git@host:owner/repo.git、SSH URL 或本地仓库路径。")
        if parsed.scheme != "file" and not parsed.hostname:
            raise GitError("远程仓库地址缺少主机名。")
        if parsed.password is not None or (parsed.scheme == "https" and parsed.username):
            raise GitError("仓库地址不能包含密码等登录凭据。")
        if parsed.query or parsed.fragment:
            raise GitError("远程仓库地址不能包含查询参数或片段。")
    elif not (Path(value).is_absolute() or re.match(r"^[^\s@:]+@[^\s:]+:.+", value)):
        raise GitError("请填写 SSH 地址或本地仓库的绝对路径。")
    return value


def validate_git_identity(name: str, email: str) -> None:
    if not name.strip() or not email.strip():
        raise GitError("请填写 Git 提交姓名和邮箱。")
    if any(ord(char) < 32 for char in name + email):
        raise GitError("提交信息不能包含换行或控制字符。")


def validate_compare_tool(value: str) -> str:
    if value not in COMPARE_TOOLS:
        raise GitError("对比工具配置无效，请在“设置”中重新选择。")
    return value


class GitRepository:
    def __init__(self, path: Path):
        self.path = path.expanduser().resolve()
        if not self.path.is_dir():
            raise GitError("所选目录不是 Git 工作区。")
        top_output = self.run(["rev-parse", "--show-toplevel"], check=False).strip()
        if not top_output:
            raise NotGitRepositoryError("所选目录不是 Git 工作区。")
        top = Path(top_output).resolve()
        if top != self.path:
            raise GitError("所选目录没有独立的 Git 工作区。")
        git_directory = self.run(["rev-parse", "--absolute-git-dir"]).strip()
        if not git_directory:
            raise GitError("无法确定 Git 元数据目录。")
        self.metadata_path = Path(git_directory).resolve() / METADATA_DIRECTORY
        self.last_local_sync_stash_ref: Optional[str] = None

    def run(
        self,
        args: Sequence[str],
        check: bool = True,
        *,
        input: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            input=input,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if check and result.returncode != 0:
            message = result.stderr.strip() or result.stdout.strip() or "Git 操作失败。"
            raise GitError(message)
        return result.stdout

    def run_bytes(self, args: Sequence[str], *, input: Optional[bytes] = None) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitError(message or "Git 操作失败。")
        return result.stdout

    def remote_url(self) -> str:
        return self.run(["config", "--get", "remote.origin.url"], check=False).strip()

    def release_repository(self) -> str:
        history = self.release_repository_history()
        if history:
            return history[0]
        configured = self.run(["config", "--local", "--get", "codeversionmanager.releaseRepository"],
                              check=False).strip()
        if configured:
            return configured
        coordinates = github_repository_coordinates(self.remote_url())
        return "/".join(coordinates) if coordinates else ""

    def configure_release_repository(self, repository: str) -> None:
        self.run(["config", "--local", "codeversionmanager.releaseRepository",
                  validate_release_repository(repository)])

    def release_repository_history(self) -> List[str]:
        value = self.run(["config", "--local", "--get", "codeversionmanager.releaseRepositoryHistory"],
                         check=False)
        try:
            values = json.loads(value)
        except ValueError:
            return []
        if not isinstance(values, list):
            return []
        history, seen = [], set()
        for value in values:
            if not isinstance(value, str):
                continue
            try:
                repository = validate_release_repository(value)
            except GitError:
                continue
            if repository.lower() not in seen:
                history.append(repository)
                seen.add(repository.lower())
        return history

    def record_release_repository(self, repository: str) -> None:
        """Remember a target only after its formal Release was confirmed."""
        repository = validate_release_repository(repository)
        history = [repository] + [item for item in self.release_repository_history()
                                  if item.lower() != repository.lower()]
        self.run(["config", "--local", "codeversionmanager.releaseRepositoryHistory",
                  json.dumps(history, ensure_ascii=False)])

    def git_provider(self) -> str:
        configured = self.run(["config", "--get", "codeversionmanager.gitProvider"], check=False).strip()
        if configured:
            try:
                return validate_git_provider(configured)
            except GitError:
                pass
        return provider_for_remote(self.remote_url()) or GIT_PROVIDER_GITHUB

    def gitlab_host(self) -> str:
        configured = self.run(["config", "--get", "codeversionmanager.gitlabHost"], check=False).strip()
        try:
            return validate_gitlab_host(configured)
        except GitError:
            return GITLAB_DEFAULT_HOST

    def push_timeout_seconds(self) -> int:
        configured = self.run(
            ["config", "--get", "codeversionmanager.pushTimeout"], check=False
        ).strip()
        if not configured:
            return PUSH_TIMEOUT
        try:
            seconds = int(configured)
        except ValueError:
            raise GitError("推送超时配置无效，请在“Git 账号”中设置 1–60 分钟。") from None
        if not 60 <= seconds <= MAX_PUSH_TIMEOUT:
            raise GitError("推送超时必须为 1–60 分钟，请在“Git 账号”中重新设置。")
        return seconds

    def compare_tool(self) -> str:
        configured = self.run(
            ["config", "--get", "codeversionmanager.compareTool"], check=False
        ).strip()
        if not configured:
            return DEFAULT_COMPARE_TOOL
        return validate_compare_tool(configured)

    def configure_compare_tool(self, compare_tool: str) -> None:
        self.run([
            "config", "--local", "codeversionmanager.compareTool",
            validate_compare_tool(compare_tool),
        ])

    def configure_remote(
        self,
        remote_url: str,
        name: str,
        email: str,
        push_timeout: Optional[int] = None,
        compare_tool: Optional[str] = None,
        git_provider: Optional[str] = None,
        gitlab_host: Optional[str] = None,
    ) -> None:
        remote_url = validate_remote_url(remote_url)
        validate_git_identity(name, email)
        git_provider = validate_git_provider(git_provider or self.git_provider())
        gitlab_host = validate_gitlab_host(gitlab_host if gitlab_host is not None else self.gitlab_host())
        if compare_tool is not None:
            compare_tool = validate_compare_tool(compare_tool)
        if push_timeout is not None and (
            not isinstance(push_timeout, int) or not 60 <= push_timeout <= MAX_PUSH_TIMEOUT
        ):
            raise GitError("推送超时必须为 1–60 分钟。")
        if "origin" not in self.run(["remote"]).splitlines():
            self.run(["remote", "add", "origin", remote_url])
        else:
            self.run(["config", "--local", "--replace-all", "remote.origin.url", remote_url])
            self.run(["config", "--local", "--unset-all", "remote.origin.pushurl"], check=False)
        self.run(["config", "--local", "user.name", name.strip()])
        self.run(["config", "--local", "user.email", email.strip()])
        self.run(["config", "--local", "codeversionmanager.gitProvider", git_provider])
        self.run(["config", "--local", "codeversionmanager.gitlabHost", gitlab_host])
        self.run(["config", "--local", "--unset-all", "codeversionmanager.username"], check=False)
        self.run(["config", "--local", "--unset-all", "codeversionmanager.autoSync"], check=False)
        if push_timeout is not None:
            self.run(["config", "--local", "codeversionmanager.pushTimeout", str(push_timeout)])
        if compare_tool is not None:
            self.run([
                "config", "--local", "codeversionmanager.compareTool",
                compare_tool,
            ])

    def _run_remote(self, args: Sequence[str], remote_url: str) -> str:
        remote_url = validate_remote_url(remote_url)
        checking_push = bool(args and args[0] == "push" and "--dry-run" in args)
        pushing = bool(args and args[0] == "push" and not checking_push)
        fetching = bool(args and args[0] == "fetch")
        timeout = self.push_timeout_seconds() if pushing or fetching else REMOTE_TIMEOUT
        environment = os.environ.copy()
        environment.update({
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false",
            "SSH_ASKPASS_REQUIRE": "never",
            "LC_ALL": "C",
        })
        default_ssh = "GIT_SSH_COMMAND" not in environment
        environment.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes -oConnectTimeout=15")
        network_unreachable = re.compile(
            r"^ssh: connect to host [^\r\n]+ port [0-9]+: Network is unreachable\s*$",
            re.IGNORECASE | re.MULTILINE,
        )
        ipv4_retried = False
        try:
            for attempt in range(2):
                result = run_remote_process(
                    ["git", "-C", str(self.path), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=environment,
                    timeout=timeout,
                )
                if (result.returncode == 0 or attempt or not default_ssh
                        or Path(remote_url).is_absolute()
                        or not network_unreachable.search(result.stderr or result.stdout)):
                    break
                # SSH failed before connecting. Keep the same Git arguments and leases.
                environment = dict(environment, GIT_SSH_COMMAND="ssh -4 -oBatchMode=yes -oConnectTimeout=15")
                ipv4_retried = True
        except subprocess.TimeoutExpired as error:
            output = error.stderr or error.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            output = redact_git_output(output)
            last_output = "\n".join(output.replace("\r", "\n").splitlines()[-8:])[-2000:]
            phase = "推送分支与版本标签" if pushing else "获取远程分支和版本标签" if fetching else "连接或读取远程仓库"
            if checking_push:
                phase = "预检查推送权限（不上传版本）"
            message = (
                f"远程操作超时：{phase}超过 {timeout} 秒。\n"
                "本地提交和版本标签均已保留，不要重新发布同一版本。\n"
                "超时不能确认远程是否已经接收更新；恢复网络后点击“刷新”重新比较两端，再选择同步方向。\n"
                "请检查网络、代理或 VPN；读取成功不代表上传链路正常。"
            )
            if pushing:
                message += "\n传输缓慢时可在“Git 账号”中调整推送超时，默认 15 分钟。"
            if last_output:
                message += "\n\nGit 最后输出：\n" + last_output
            raise RemoteTimeoutError(message) from None
        except OSError as error:
            raise GitError(f"无法执行远程 Git 操作：{error}") from error
        if result.returncode != 0:
            message = redact_git_output(
                result.stderr.strip() or result.stdout.strip() or "远程 Git 操作失败。"
            )
            if re.search(r"(?:connection|operation|connect) timed out|connection timeout", message, re.IGNORECASE):
                raise RemoteTimeoutError("远程连接或传输超时，结果待确认。\n" + message)
            if network_unreachable.search(message):
                detail = (
                    "已使用 IPv4 自动重试一次，仍未连接成功。" if ipv4_retried else
                    "已设置自定义 GIT_SSH_COMMAND，程序保留原命令，未自动重试。" if not default_ssh else
                    "请检查远程连接所使用的网络配置。"
                )
                raise GitError(
                    "SSH 网络不可达。" + detail + "\n"
                    "请检查网络、路由、代理或 VPN；可在终端保留当前 SSH 配置，添加 -4 诊断 IPv4 连接。"
                    "详细步骤见 INSTALL 的“SSH 网络不可达”章节。\n"
                    "本地提交和版本标签均已保留，无需重新发布。\n\nGit 原始错误：\n" + message
                )
            try:
                gitlab_host = self.gitlab_host()
            except (AttributeError, GitError, TypeError):
                gitlab_host = GITLAB_DEFAULT_HOST
            remote_provider = provider_for_remote(remote_url, gitlab_host)
            if remote_provider == GIT_PROVIDER_GITHUB:
                if re.search(r"Permission denied \(publickey(?:,[^)]*)?\)", message, re.IGNORECASE):
                    raise GitError(
                        "GitHub 尚未接受本机 SSH 密钥。\n"
                        "请在“Git 账号”中点击“SSH 公钥设置”，将本机 .pub 公钥添加到 GitHub，"
                        "并在终端运行 ssh -T git@github.com 验证。加密私钥需先用 ssh-add 解锁。\n"
                        "不要上传或发送没有 .pub 后缀的私钥。本地提交和版本标签均已保留。\n\n"
                        "Git 原始错误：\n" + message
                    )
                if "Host key verification failed" in message:
                    raise GitError(
                        "尚未建立可信的 GitHub SSH 主机连接。请在终端运行 ssh -T git@github.com，"
                        "核对 GitHub 官方公布的主机指纹后确认；不要关闭主机密钥检查。\n"
                        "本地提交和版本标签均已保留。\n\nGit 原始错误：\n" + message
                    )
                if re.search(r"permission to .+ denied to|write access to repository not granted", message, re.IGNORECASE):
                    raise GitError(
                        "GitHub 拒绝当前 SSH 账号写入仓库。请检查密钥所属账号的仓库写权限，"
                        "以及分支保护规则和组织授权要求。\n"
                        "本地提交和版本标签均已保留，无需再次发布。\n\nGit 原始错误：\n" + message
                    )
            elif remote_provider == GIT_PROVIDER_GITLAB:
                ssh_host = remote_host_and_path(remote_url)[0]
                if re.search(r"Permission denied \(publickey(?:,[^)]*)?\)", message, re.IGNORECASE):
                    raise GitError(
                        f"GitLab（{ssh_host}）尚未接受本机 SSH 密钥。请使用“GitLab SSH 公钥设置”"
                        "添加 .pub 公钥，并检查密钥所属账号的仓库权限。\n"
                        "不要上传或发送私钥。本地提交和版本标签均已保留。\n\nGit 原始错误：\n" + message
                    )
                if "Host key verification failed" in message:
                    raise GitError(
                        f"尚未建立可信的 GitLab（{ssh_host}）SSH 主机连接。请核对实例管理员公布的主机指纹；"
                        "不要关闭主机密钥检查。\n本地提交和版本标签均已保留。\n\nGit 原始错误：\n" + message
                    )
                if re.search(r"not allowed to force push(?: code)? to a\s+protected branch", message, re.IGNORECASE):
                    raise GitError(
                        f"GitLab（{ssh_host}）拒绝强制覆盖受保护分支。SSH 连接和身份认证已通过，"
                        "但目标分支的保护规则不允许此次历史覆盖。\n"
                        "请打开项目 Settings → Repository → Branch rules（分支规则）或 "
                        "Protected branches（受保护分支），检查目标分支（如 main）的规则及当前账号推送权限。\n"
                        "仅在确认以本地替换远程历史时，由有权限的用户临时开启 Allow force push（允许强制推送）；"
                        "覆盖完成后可关闭。需要保留远程历史时应先整合，程序不会更改服务器保护规则。\n"
                        "“保存并验证连接”的推送预检查不能保证实际覆盖获准。"
                        "处理后点击“刷新”，重新核对差异再执行“覆盖远程”。\n"
                        "本地提交和版本标签均已保留，无需再次发布。\n\nGit 原始错误：\n" + message
                    )
                if re.search(r"permission to .+ denied to|not allowed to push|You are not allowed to push", message, re.IGNORECASE):
                    raise GitError(
                        f"GitLab（{ssh_host}）拒绝当前账号写入仓库。请检查项目成员权限及分支保护规则。\n"
                        "本地提交和版本标签均已保留，无需再次发布。\n\nGit 原始错误：\n" + message
                    )
            raise GitError(message)
        return result.stdout

    def check_remote_connection(self) -> str:
        if not self.current_branch():
            remote_url = self._sync_target()
            self._run_remote(["ls-remote", "--", remote_url], remote_url)
            return "远程仓库可读取；当前正在查看历史版本，未检查推送权限。请返回工作分支再验证。"
        snapshot = self.sync_snapshot()
        status = self.remote_sync_status(snapshot)
        if status.state == "unavailable":
            raise GitError(status.message)
        if not snapshot.refs:
            return "远程可读取；尚无本地提交，未检查推送权限。"
        if status.state == "pending" and not status.remote_changes:
            raise GitError(status.remote_message or status.message)
        if status.can_sync_remote:
            return (
                "远程可读取，推送预检查通过，当前分支和所属版本标签覆盖预检查通过，未上传版本。"
                "服务器分支保护等规则仍可能在实际推送时拒绝覆盖。"
            )
        if not status.remote_changes:
            return "远程可读取；当前分支和所属版本标签已一致，当前无需上传。"
        if status.remote_changes:
            raise GitError(status.remote_message)
        return "远程可读取。"

    def _sync_target(self) -> str:
        urls = self.run(
            ["remote", "get-url", "--push", "--all", "origin"], check=False
        ).splitlines()
        if len(urls) != 1:
            raise GitError("请先通过“Git 账号”配置唯一的 origin 远程仓库地址。")
        return validate_remote_url(urls[0])

    @staticmethod
    def _managed_ref(ref: str) -> bool:
        return ref.startswith("refs/heads/") or (
            ref.startswith("refs/tags/") and parse_version_tag(ref) is not None
        ) or remark_version(ref) is not None

    @staticmethod
    def _owned_ref(ref: str, branch: str) -> bool:
        parsed = parse_version_tag(ref)
        return parsed is not None and (
            (branch == "main" and parsed[0] is None) or (branch != "main" and parsed[0] == branch)
        )

    @classmethod
    def _owned_remark_ref(cls, ref: str, branch: str) -> bool:
        version = remark_version(ref)
        return version is not None and cls._owned_ref("refs/tags/" + version, branch)

    @classmethod
    def _sync_refs(cls, snapshot: RemoteSyncSnapshot, refs: Dict[str, str]) -> Dict[str, str]:
        if snapshot.scope == "all":
            return dict(refs)
        if snapshot.scope != "branch":
            raise GitError("未知同步范围，请重新检查同步状态。")
        branch = snapshot.branch_ref[len("refs/heads/"):]
        return {ref: oid for ref, oid in refs.items()
                if ref == snapshot.branch_ref or cls._owned_ref(ref, branch)
                or cls._owned_remark_ref(ref, branch)}

    @staticmethod
    def _sync_scope_label(snapshot: RemoteSyncSnapshot) -> str:
        if snapshot.scope == "all":
            return "全部分支、版本标签及备注"
        return "分支 " + snapshot.branch_ref[len("refs/heads/"):] + " 及所属版本标签和备注"

    def _sync_branch_base(self, snapshot: RemoteSyncSnapshot, refs: Dict[str, str]) -> Optional[str]:
        branch = snapshot.branch_ref[len("refs/heads/"):]
        if snapshot.scope == "all" or branch == "main" or snapshot.branch_ref not in refs:
            return None
        bases = {parsed[1].split("-beta.", 1)[0]
                 for ref in self._sync_refs(snapshot, refs)
                 for parsed in [parse_version_tag(ref)] if parsed is not None}
        if len(bases) > 1:
            raise GitError(f"{branch} 存在多套 beta 基线，请先检查分支版本。")
        if bases:
            return next(iter(bases))
        cached = self.run(["config", "--local", "--get", f"branch.{branch}.codeVersionManagerBase"], check=False).strip()
        if cached and refs[snapshot.branch_ref] == dict(snapshot.refs).get(snapshot.branch_ref):
            return cached
        formal = {}
        for ref, oid in refs.items():
            parsed = parse_version_tag(ref)
            if parsed and parsed[0] is None:
                commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"]).strip()
                formal.setdefault(commit, []).append(parsed[1])
        for commit in self.run(["rev-list", "--first-parent", refs[snapshot.branch_ref]]).splitlines():
            if commit in formal:
                if len(formal[commit]) != 1:
                    raise GitError(f"{branch} 的创建点存在多个正式标签，无法唯一确认基线。")
                return formal[commit][0]
        raise GitError(f"无法确认 {branch} 的正式基线，请先切换 main 同步正式版本。")

    def _validate_sync_source(
        self, snapshot: RemoteSyncSnapshot, source: Dict[str, str], other: Dict[str, str], side: str,
    ) -> None:
        if snapshot.scope == "all":
            self._validate_mirror_source(source, side)
            return
        scoped = self._sync_refs(snapshot, source)
        if "refs/heads/main" not in source:
            raise GitError(f"{side}缺少 main，请先切换 main 发布或同步正式版本。")
        self._validate_mirror_source({"refs/heads/main": source["refs/heads/main"], **scoped}, side)
        base = self._sync_branch_base(snapshot, source)
        if base is not None:
            ref = "refs/tags/" + base
            if ref not in source or source.get(ref) != other.get(ref) or "refs/heads/main" not in other:
                raise GitError(f"正式基线 {base} 在两端缺失或不一致，请先切换 main 同步正式版本。")
            commit = self.run(["rev-parse", "--verify", f"{source[ref]}^{{commit}}"]).strip()
            if not all(self._contains_commit(commit, head) for head in (
                source[snapshot.branch_ref], source["refs/heads/main"], other["refs/heads/main"],
            )):
                raise GitError(f"正式基线 {base} 不在分支或 main 历史中，请先检查 main 和分支基线。")
            for ref, oid in scoped.items():
                if ref.startswith("refs/tags/"):
                    tag_commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"]).strip()
                    if not self._contains_commit(tag_commit, source[snapshot.branch_ref]):
                        raise GitError(f"{ref} 不属于当前分支历史，请先检查 beta 标签。")

    def _local_refs(self) -> Dict[str, str]:
        refs = {}
        for line in self.run([
            "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
            "refs/heads/", "refs/tags/", REMARK_REF_PREFIX,
        ]).splitlines():
            ref, oid, *symref = line.split()
            if remark_version(ref) is not None and symref:
                raise GitError("版本备注引用不能是符号引用，请修复后重试。")
            if self._managed_ref(ref):
                refs[ref] = oid
        return refs

    def _remote_refs(self, remote_url: str) -> Dict[str, str]:
        refs = {}
        for line in self._run_remote(["ls-remote", "--refs", "--", remote_url], remote_url).splitlines():
            fields = line.split()
            if len(fields) == 2 and self._managed_ref(fields[1]):
                refs[fields[1]] = fields[0]
        return refs

    def _contains_commit(self, commit: str, head: str) -> bool:
        result = subprocess.run(
            ["git", "-C", str(self.path), "merge-base", "--is-ancestor", commit, head],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if result.returncode not in (0, 1):
            raise GitError(result.stderr.strip() or "无法判断提交的合并关系。")
        return result.returncode == 0

    def _ensure_objects(self, remote_url: str, refs: Dict[str, str]) -> None:
        self._ensure_full_history()
        if not refs:
            return
        output = self.run(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            input="\n".join(sorted(set(refs.values()))) + "\n",
        )
        missing = [line.split()[0] for line in output.splitlines() if line.endswith(" missing")]
        if missing:
            self._run_remote([
                "fetch", "--no-tags", "--refmap=", "--no-auto-gc", "--no-recurse-submodules",
                remote_url, *missing,
            ], remote_url)

    def _ensure_full_history(self) -> None:
        if self.run(["rev-parse", "--is-shallow-repository"]).strip() == "true":
            raise GitError("当前为浅克隆，历史不完整；请先获取完整历史再执行版本同步或合并。")

    def _shared_release_branches(
        self, oid: str, local: Dict[str, str], remote: Dict[str, str],
    ) -> List[str]:
        commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"]).strip()
        return [
            prefix + ref[len("refs/heads/"):]
            for prefix, refs in (("本地 ", local), ("origin/", remote))
            for ref, head in refs.items()
            if ref.startswith("refs/heads/") and ref != "refs/heads/main"
            and self._contains_commit(commit, head)
        ]

    def _validate_sync_confirmation(self, snapshot: RemoteSyncSnapshot, status: RemoteSyncStatus) -> None:
        current = self.sync_snapshot(scope=snapshot.scope)
        if (status.snapshot != snapshot or current.remote_url != snapshot.remote_url
                or current.branch_ref != snapshot.branch_ref
                or self._sync_refs(snapshot, dict(current.refs)) != self._sync_refs(snapshot, dict(snapshot.refs))):
            raise GitError("本地分支或版本标签已变化，请刷新后重新确认。")
        remote = self._remote_refs(snapshot.remote_url)
        if self._sync_refs(snapshot, remote) != self._sync_refs(snapshot, dict(status.remote_refs)):
            raise GitError("远程分支或版本标签已变化，请刷新后重新确认。")
        if snapshot.scope == "branch" and snapshot.branch_ref != "refs/heads/main":
            bases = {parsed[1].split("-beta.", 1)[0]
                     for refs in (dict(snapshot.refs), dict(status.remote_refs))
                     for ref in self._sync_refs(snapshot, refs)
                     for parsed in [parse_version_tag(ref)] if parsed is not None}
            if not bases:
                base = self._sync_branch_base(snapshot, dict(snapshot.refs))
                if base is not None:
                    bases.add(base)
            for base in bases:
                ref = "refs/tags/" + base
                if (dict(current.refs).get(ref) != dict(snapshot.refs).get(ref)
                        or remote.get(ref) != dict(status.remote_refs).get(ref)):
                    raise GitError("正式基线标签已变化，请刷新后重新确认。")

    def sync_snapshot(self, require_versions: bool = False, scope: str = "branch") -> RemoteSyncSnapshot:
        if scope not in ("branch", "all"):
            raise GitError("未知同步范围。")
        self._assert_no_operation()
        self._ensure_full_history()
        branch = self.current_branch()
        if not branch:
            raise GitError("查看历史版本时不能执行覆盖操作，请先返回工作分支。")
        remote_url = self._sync_target()
        refs = tuple(sorted(self._local_refs().items()))
        if require_versions and not any(ref.startswith("refs/tags/") for ref, _oid in refs):
            raise GitError("仓库尚无可同步的版本，请先在 main 发布版本。")
        return RemoteSyncSnapshot(remote_url, f"refs/heads/{branch}", refs, scope)

    def _validate_mirror_source(self, refs: Dict[str, str], side: str) -> None:
        if "refs/heads/main" not in refs:
            raise GitError(f"{side}来源缺少 main，不能作为整仓覆盖准本；请先在 main 发布或选择另一同步方向。")
        for ref, oid in refs.items():
            commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"], check=False).strip()
            if not commit:
                raise GitError(f"{side}引用 {ref} 的提交对象不可用，请获取完整历史后刷新。")
            if ref.startswith("refs/heads/"):
                self._validate_branch_name(ref[len("refs/heads/"):])
                if commit != oid:
                    raise GitError(f"{side}分支 {ref} 没有直接指向提交，已停止同步。")
            if remark_version(ref) is not None:
                self._remark_contents(oid)
            self.run(["rev-list", "--count", commit])

    def _assert_sync_worktrees(self, snapshot: RemoteSyncSnapshot, desired: Dict[str, str]) -> str:
        before = dict(snapshot.refs)
        target = snapshot.branch_ref if snapshot.branch_ref in desired else "refs/heads/main"
        if target not in desired:
            raise GitError("本地缺少可返回的 main，不能删除当前分支；请先同步 main。")
        for ref in sorted(set(before) | set(desired)):
            if ref.startswith("refs/heads/") and (before.get(ref) != desired.get(ref) or ref == target):
                self._assert_branch_not_in_other_worktree(ref[len("refs/heads/"):])
        return target

    def remote_sync_status(self, snapshot: RemoteSyncSnapshot) -> RemoteSyncStatus:
        label = self._sync_scope_label(snapshot)
        try:
            remote = self._remote_refs(snapshot.remote_url)
            needed = self._sync_refs(snapshot, remote)
            if snapshot.scope == "branch" and snapshot.branch_ref != "refs/heads/main":
                needed.update({ref: oid for ref, oid in remote.items()
                               if ref == "refs/heads/main" or self._owned_ref(ref, "main")})
            self._ensure_objects(snapshot.remote_url, needed)
            self._ensure_full_history()
        except GitError as error:
            return RemoteSyncStatus("unavailable", f"无法检查同步状态：{error}\n修复后点击“刷新”。", snapshot=snapshot)
        local = dict(snapshot.refs)
        differences = self._ref_differences(self._sync_refs(snapshot, local), self._sync_refs(snapshot, remote))
        local_available = remote_available = bool(differences)
        local_message = remote_message = label + "已与远程一致。"
        baseline_error = ""
        if not differences and snapshot.scope == "branch" and snapshot.branch_ref != "refs/heads/main":
            try:
                self._validate_sync_source(snapshot, local, remote, "本地")
            except GitError as error:
                baseline_error = str(error)
                local_message = remote_message = baseline_error
        if differences:
            try:
                self._validate_sync_source(snapshot, remote, local, "远程")
                desired = {ref: oid for ref, oid in local.items() if ref not in self._sync_refs(snapshot, local)}
                desired.update(self._sync_refs(snapshot, remote))
                if not self._remarks_only(snapshot, local, remote):
                    self._assert_sync_worktrees(snapshot, desired)
                local_message = "以远程为准覆盖" + label + "，包括回退和删除范围内的本地独有项。"
            except GitError as error:
                local_available = False
                local_message = str(error)
            try:
                self._validate_sync_source(snapshot, local, remote, "本地")
                self.push_timeout_seconds()
                self._run_remote(self._push_ref_differences(snapshot, remote, dry_run=True), snapshot.remote_url)
                remote_message = "推送预检查通过；以本地为准覆盖" + label + "，包括回退和删除范围内的远程独有项。"
            except GitError as error:
                remote_available = False
                remote_message = f"远程覆盖预检查失败：{error}"
        comparisons, error = self._sync_comparisons(snapshot, remote) if differences else ((), "")
        if error or any(item.relationship == "unknown" for item in comparisons):
            local_available = remote_available = False
            local_message = remote_message = "提交历史不完整，无法确认覆盖内容，请获取完整历史后刷新。"
        message = (f"{label}共 {len(differences)} 项差异，请核对并选择覆盖方向。"
                   if differences else label + "已与远程一致。")
        if baseline_error:
            message = baseline_error
        return RemoteSyncStatus(
            "pending" if differences or baseline_error else "synced", message,
            local_available, remote_available, differences, differences,
            tuple(sorted(remote.items())), local_message, remote_message,
            comparisons, error, snapshot,
        )

    def _sync_comparisons(
        self, snapshot: RemoteSyncSnapshot, remote_refs: Dict[str, str],
    ) -> Tuple[Tuple[RefComparison, ...], str]:
        local_refs = self._sync_refs(snapshot, dict(snapshot.refs))
        remote_refs = self._sync_refs(snapshot, remote_refs)
        comparison_error = ""
        if remote_refs:
            object_ids = sorted(set(remote_refs.values()))
            objects = self.run(
                ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                input="\n".join(object_ids) + "\n",
            )
            missing = [line.split()[0] for line in objects.splitlines() if line.endswith(" missing")]
            if missing:
                try:
                    # Fetch missing objects without changing branches, tags or the worktree.
                    self._run_remote([
                        "fetch", "--no-tags", "--no-auto-gc", "--refmap=",
                        "--no-recurse-submodules",
                        snapshot.remote_url, *missing,
                    ], snapshot.remote_url)
                except GitError as error:
                    comparison_error = f"获取远程提交详情失败：{error}"

        commits = {}
        code_objects = {oid for refs in (local_refs, remote_refs) for ref, oid in refs.items()
                        if remark_version(ref) is None}
        for object_id in sorted(code_objects):
            try:
                commit_id = self.run(["rev-parse", "--verify", f"{object_id}^{{commit}}"]).strip()
                details = self.run([
                    "show", "--no-patch", "--format=%H%x00%ci%x00%s", commit_id,
                ]).strip().split("\0", 2)
                version_note = ""
                if object_id != commit_id:
                    tag = self.run(["cat-file", "-p", object_id])
                    version_note = tag.split("\n\n", 1)[-1].strip()
                commits[object_id] = SyncCommit(*details, version_note=version_note) if len(details) == 3 else None
            except GitError:
                commits[object_id] = None

        def with_versions(object_id: Optional[str], refs: Dict[str, str]) -> Optional[SyncCommit]:
            commit = commits.get(object_id)
            if not commit:
                return None
            versions = tuple(sorted((
                display_version(ref[len("refs/tags/"):]) for ref, oid in refs.items()
                if ref.startswith("refs/tags/") and commits.get(oid)
                and commits[oid].oid == commit.oid
            ), key=version_sort_key, reverse=True))
            return SyncCommit(commit.oid, commit.date, commit.subject, versions, commit.version_note)

        shallow = self.run(["rev-parse", "--is-shallow-repository"]).strip() == "true"
        all_refs = set(local_refs) | set(remote_refs)
        refs = sorted((ref for ref in all_refs if ref.startswith("refs/heads/")),
                      key=lambda ref: (ref != "refs/heads/main", ref))
        refs += sorted((ref for ref in all_refs if ref.startswith("refs/tags/")),
                       key=version_sort_key, reverse=True)
        comparisons = []
        for ref in refs:
            local_oid, remote_oid = local_refs.get(ref), remote_refs.get(ref)
            if local_oid == remote_oid:
                continue
            local = with_versions(local_oid, local_refs)
            remote = with_versions(remote_oid, remote_refs)
            local_count = remote_count = 0
            if local_oid == remote_oid:
                relationship = "same"
            elif not local_oid:
                relationship = "remote_only"
            elif not remote_oid:
                relationship = "local_only"
            elif not local or not remote:
                relationship = "unknown"
            elif local.oid == remote.oid:
                relationship = "tag_changed"
            elif shallow:
                relationship = "unknown"
            else:
                try:
                    counts = self.run([
                        "rev-list", "--left-right", "--count", f"{local.oid}...{remote.oid}",
                    ]).split()
                    local_count, remote_count = map(int, counts)
                    if not remote_count:
                        relationship = "local_ahead"
                    elif not local_count:
                        relationship = "remote_ahead"
                    elif self.run(["merge-base", local.oid, remote.oid], check=False).strip():
                        relationship = "diverged"
                    else:
                        relationship = "unrelated"
                except (GitError, ValueError):
                    relationship = "unknown"
            comparisons.append(RefComparison(
                RefDifference(ref, local_oid, remote_oid), local, remote,
                relationship, local_count, remote_count,
            ))
        for ref in sorted(ref for ref in all_refs if remark_version(ref) is not None):
            local_oid, remote_oid = local_refs.get(ref), remote_refs.get(ref)
            if local_oid == remote_oid:
                continue
            version = remark_version(ref)
            sides = []
            try:
                for oid, side_refs in ((local_oid, local_refs), (remote_oid, remote_refs)):
                    tag = side_refs.get("refs/tags/" + version)
                    commit = self.run(["rev-parse", "--verify", f"{tag}^{{commit}}"]).strip() if tag else ""
                    text = self._remark_contents(oid).get(commit, "") if oid else ""
                    sides.append(SyncCommit(commit, "", "", version_note=text) if oid else None)
                comparisons.append(RefComparison(
                    RefDifference(ref, local_oid, remote_oid), *sides, "remark_changed",
                ))
            except GitError as error:
                comparison_error = f"读取版本备注失败：{error}"
        return tuple(comparisons), comparison_error

    @classmethod
    def _remarks_only(cls, snapshot: RemoteSyncSnapshot, local: Dict[str, str], remote: Dict[str, str]) -> bool:
        differences = cls._ref_differences(cls._sync_refs(snapshot, local), cls._sync_refs(snapshot, remote))
        return bool(differences) and all(remark_version(item.ref) is not None for item in differences)

    @staticmethod
    def _ref_differences(
        source: Dict[str, str], target: Dict[str, str],
    ) -> Tuple[RefDifference, ...]:
        return tuple(
            RefDifference(ref, source.get(ref), target.get(ref))
            for ref in sorted(set(source) | set(target))
            if source.get(ref) != target.get(ref)
        )

    @classmethod
    def _push_ref_differences(
        cls, snapshot: RemoteSyncSnapshot, remote_refs: Dict[str, str], dry_run: bool = False,
    ) -> List[str]:
        local_refs = cls._sync_refs(snapshot, dict(snapshot.refs))
        remote_refs = cls._sync_refs(snapshot, remote_refs)
        args = ["push", "--atomic", "--porcelain", "--no-follow-tags"]
        args.extend(["--dry-run", "--no-verify"] if dry_run else ["--progress"])
        refspecs = []
        for ref in sorted(set(local_refs) | set(remote_refs)):
            local_oid, remote_oid = local_refs.get(ref), remote_refs.get(ref)
            if local_oid == remote_oid:
                continue
            args.append(f"--force-with-lease={ref}:{remote_oid or ''}")
            if local_oid is None:
                refspecs.append(f":{ref}")
            else:
                # --force-with-lease authorizes the rewrite only for the
                # inspected old OID. A '+' refspec bypasses that protection.
                refspecs.append(f"{local_oid}:{ref}")
        if not refspecs:
            raise GitError("本地和远程没有待同步的引用差异。")
        return [*args, "origin", *refspecs]

    def sync_remote(self, scope: str = "branch") -> None:
        """Programmatic entry: same snapshot/preflight/recovery as the UI."""
        snapshot = self.sync_snapshot(scope=scope)
        if not snapshot.refs:
            raise GitError("仓库尚无可同步的版本，请先在 main 发布版本。")
        status = self.remote_sync_status(snapshot)
        if status.state == "synced":
            self._refresh_tracking_refs(dict(status.remote_refs), snapshot=snapshot)
            return
        if not status.can_sync_remote:
            raise GitError(status.remote_message or status.message)
        self.sync_remote_from_local(snapshot, status)

    def _recovery_namespace(self, direction: str) -> str:
        return f"refs/code-version-manager/recovery/{int(time.time())}-{uuid.uuid4().hex[:8]}/{direction}"

    def _save_recovery_refs(
        self, namespace: str, refs: Dict[str, Optional[str]], prefix: str,
    ) -> List[str]:
        saved = []
        for ref, object_id in sorted(refs.items()):
            if object_id is None:
                continue
            if ref.startswith("refs/heads/"):
                suffix = "heads/" + ref[len("refs/heads/"):]
            elif ref.startswith("refs/tags/"):
                suffix = "tags/" + ref[len("refs/tags/"):]
            elif remark_version(ref) is not None:
                suffix = ref[len("refs/"):]
            else:
                continue
            recovery_ref = f"{namespace}/{prefix}/{suffix}"
            self.run(["update-ref", recovery_ref, object_id])
            saved.append(recovery_ref)
        return saved

    def _save_metadata_recovery(self, namespace: str) -> Path:
        recovery_name = namespace.split("/")[-2]
        recovery_path = self.metadata_path / "recovery" / recovery_name
        recovery_path.mkdir(parents=True, exist_ok=True)
        manifests = self.metadata_path / MANIFEST_DIRECTORY
        if manifests.is_dir():
            shutil.copytree(manifests, recovery_path / MANIFEST_DIRECTORY, dirs_exist_ok=True)
        changelog = self.metadata_path / MANAGER_CHANGELOG
        if changelog.is_file():
            shutil.copy2(changelog, recovery_path / MANAGER_CHANGELOG)
        common = Path(self.run(["rev-parse", "--git-common-dir"]).strip())
        config = (common if common.is_absolute() else self.path / common) / "config"
        if config.is_file():
            shutil.copy2(config, recovery_path / "git-config")
        (recovery_path / "state.json").write_text(json.dumps({
            "branch": self.current_branch(),
            "head": self.run(["rev-parse", "--verify", "HEAD"], check=False).strip(),
            "tracking_refs": self._origin_tracking_refs(),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return recovery_path

    @contextmanager
    def _open_recovery_root(self):
        """Pin the Git, metadata and recovery directories without following links."""
        descriptors = []
        identity = []
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            for name in (str(self.metadata_path.parent), METADATA_DIRECTORY, "recovery"):
                try:
                    descriptor = os.open(name, flags, **({"dir_fd": descriptors[-1]} if descriptors else {}))
                except FileNotFoundError:
                    yield None, ()
                    return
                descriptors.append(descriptor)
                info = os.fstat(descriptor)
                identity.extend((info.st_dev, info.st_ino))
            yield descriptors[-1], tuple(identity)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _recovery_cleanup_refs(self) -> Dict[str, str]:
        refs = {}
        for line in self.run([
            "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
            "refs/code-version-manager/recovery/",
        ]).splitlines():
            fields = line.split()
            if len(fields) != 2:
                raise GitError("恢复引用包含符号引用或无效记录，请先检查 Git 恢复目录。")
            refs[fields[0]] = fields[1]
        return refs

    @staticmethod
    def _recovery_tree_snapshot(parent_fd: int, name: str) -> Tuple[str, int]:
        rows, seen = [], set()
        size = 0

        def visit(directory_fd: int, child: str, relative: str) -> None:
            nonlocal size
            info = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise GitError("包含符号链接或特殊文件，已保留")
            row = (relative, info.st_dev, info.st_ino, info.st_mode, info.st_size,
                   info.st_mtime_ns, info.st_ctime_ns)
            rows.append(row)
            inode = (info.st_dev, info.st_ino)
            if inode not in seen:
                seen.add(inode)
                size += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
            if stat.S_ISDIR(info.st_mode):
                descriptor = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    actual = os.fstat(descriptor)
                    if (actual.st_dev, actual.st_ino) != inode:
                        raise GitError("恢复目录在读取时变化，请重新确认")
                    for nested in sorted(os.listdir(descriptor)):
                        visit(descriptor, nested, relative + "/" + nested)
                    after = os.fstat(descriptor)
                    if (after.st_mtime_ns, after.st_ctime_ns) != (info.st_mtime_ns, info.st_ctime_ns):
                        raise GitError("恢复目录在读取时变化，请重新确认")
                finally:
                    os.close(descriptor)

        visit(parent_fd, name, name)
        return hashlib.sha256(repr(rows).encode("utf-8", "surrogateescape")).hexdigest(), size

    def _recovery_cleanup_entry(
        self, root_fd: int, name: str, refs: Dict[str, str],
    ) -> RecoveryCleanupEntry:
        if re.fullmatch(r"[0-9]+-[0-9a-f]{8}", name) is None:
            raise GitError("名称不是应用生成的恢复点，已保留")
        prefix = f"refs/code-version-manager/recovery/{name}/"
        selected = tuple(sorted((ref, oid) for ref, oid in refs.items() if ref.startswith(prefix)))
        if any(ref.endswith("/before/worktree") for ref, _oid in selected):
            raise GitError("含工作区 stash，可能有尚未恢复的修改")
        if self.last_local_sync_stash_ref and self.last_local_sync_stash_ref.startswith(prefix):
            raise GitError("仍用于恢复同步前修改")
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise GitError("不是普通恢复目录，已保留")
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            if "ignored-worktree" in os.listdir(descriptor):
                raise GitError("含被移走的忽略文件，可能尚未恢复")
        finally:
            os.close(descriptor)
        signature, size = self._recovery_tree_snapshot(root_fd, name)
        return RecoveryCleanupEntry(name, signature, size, selected)

    def plan_recovery_cleanup(self) -> RecoveryCleanupPlan:
        self._assert_no_operation()
        root = self.metadata_path / "recovery"
        try:
            with self._open_recovery_root() as (root_fd, identity):
                if root_fd is None:
                    return RecoveryCleanupPlan(root, (), (), ())
                refs = self._recovery_cleanup_refs()
                entries, preserved = [], []
                for name in sorted(os.listdir(root_fd)):
                    try:
                        entries.append(self._recovery_cleanup_entry(root_fd, name, refs))
                    except (GitError, OSError) as error:
                        preserved.append((name, str(error)))
                return RecoveryCleanupPlan(root, identity, tuple(entries), tuple(preserved))
        except OSError as error:
            raise GitError(f"无法读取恢复文件目录（必须是普通目录）：{root}\n{error}") from error

    @staticmethod
    def _remove_recovery_tree(parent_fd: int, name: str) -> None:
        """Delete relative to pinned descriptors; links are unlinked, never followed."""
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise GitError("清理期间恢复目录被替换，已停止删除")
                for child in os.listdir(descriptor):
                    GitRepository._remove_recovery_tree(descriptor, child)
            finally:
                os.close(descriptor)
            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise GitError("清理期间恢复目录被替换，已停止删除")
            os.rmdir(name, dir_fd=parent_fd)
        else:
            os.unlink(name, dir_fd=parent_fd)

    def clear_recovery_files(self, expected: RecoveryCleanupPlan) -> str:
        self._assert_no_operation()
        current = self.plan_recovery_cleanup()
        selected = {entry.name: entry for entry in current.entries}
        if (expected.root != current.root or expected.root_identity != current.root_identity
                or any(selected.get(entry.name) != entry for entry in expected.entries)):
            raise GitError("确认后恢复目录、文件或引用已变化，请重新检查并确认清理。")
        completed, failures = 0, []
        unprocessed = len(expected.entries)
        try:
            with self._open_recovery_root() as (root_fd, identity):
                if identity != expected.root_identity:
                    raise GitError("恢复文件根目录已变化，请重新确认。")
                for entry in expected.entries:
                    try:
                        self._assert_no_operation()
                        with self._open_recovery_root() as (_current_fd, live_identity):
                            if live_identity != identity:
                                raise GitError("恢复文件根目录已变化，停止清理")
                        if self._recovery_cleanup_entry(root_fd, entry.name, self._recovery_cleanup_refs()) != entry:
                            raise GitError("恢复文件或引用已变化，停止清理")
                    except (GitError, OSError) as error:
                        failures.append(f"{entry.name}：{error}")
                        unprocessed -= 1
                        break
                    unprocessed -= 1
                    refs_deleted = False
                    try:
                        if entry.refs:
                            self.run(["update-ref", "--stdin"], input="option no-deref\n" + "".join(
                                f"delete {ref} {oid}\n" for ref, oid in entry.refs))
                            refs_deleted = True
                        with self._open_recovery_root() as (_current_fd, live_identity):
                            if live_identity != identity:
                                raise GitError("恢复文件根目录已变化，停止清理")
                        prefix = f"refs/code-version-manager/recovery/{entry.name}/"
                        if any(ref.startswith(prefix) for ref in self._recovery_cleanup_refs()):
                            raise GitError("此恢复点出现新的引用，停止清理并保留文件")
                        if self._recovery_tree_snapshot(root_fd, entry.name)[0] != entry.signature:
                            raise GitError("此恢复点文件已变化，停止清理")
                        self._remove_recovery_tree(root_fd, entry.name)
                        completed += 1
                    except (GitError, OSError) as error:
                        detail = str(error)
                        if refs_deleted:
                            try:
                                self.run(["update-ref", "--stdin"], input="option no-deref\n" + "".join(
                                    f"create {ref} {oid}\n" for ref, oid in entry.refs))
                            except GitError as restore_error:
                                detail += f"；恢复引用未还原：{restore_error}"
                        failures.append(f"{entry.name}：{detail}；剩余文件位置：{current.root / entry.name}")
                        break
        except OSError as error:
            raise GitError(f"清理恢复文件未全部完成，已清理 {completed} 个；剩余文件：{current.root}\n{error}") from error
        preserved = len(current.preserved) + len(current.entries) - len(expected.entries)
        message = (f"恢复文件清理结果：成功 {completed} 个，保留 {preserved} 项，失败 {len(failures)} 个，"
                   f"未处理 {unprocessed} 个。目录：{current.root}。")
        if failures:
            message += "\n部分文件可能已删除，尚存文件已保留；请核对后重新扫描。\n" + "\n".join(failures)
        return message

    def _ignored_path_conflicts(self, target_ref: str) -> List[str]:
        ignored_paths = self.run([
            "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
        ]).split("\0")
        target_paths = self.run([
            "ls-tree", "-r", "--name-only", "-z", target_ref,
        ]).split("\0")
        conflicts = set()
        for ignored_path in filter(None, ignored_paths):
            if ignored_path in WORKSPACE_GENERATED_FILES:
                continue
            ignored_path = ignored_path.rstrip("/")
            for target_path in filter(None, target_paths):
                if (
                    target_path == ignored_path
                    or target_path.startswith(ignored_path + "/")
                    or ignored_path.startswith(target_path + "/")
                ):
                    conflicts.add(ignored_path)
        return sorted(conflicts)

    def _move_ignored_conflicts(self, paths: Sequence[str], recovery_path: Path) -> List[str]:
        moved = []
        destination_root = recovery_path / "ignored-worktree"
        for relative in paths:
            source = self.path / relative
            if not source.exists() and not source.is_symlink():
                continue
            destination = destination_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination))
            moved.append(str(destination))
        return moved

    def _fetch_remote_refs(
        self, snapshot: RemoteSyncSnapshot, remote_refs: Dict[str, str], namespace: str,
    ) -> Dict[str, str]:
        destinations = {ref: namespace + "/" + ref[len("refs/"):] for ref in remote_refs}
        if destinations:
            self._run_remote([
                "fetch", "--no-tags", "--refmap=", "--no-recurse-submodules",
                snapshot.remote_url, *[f"+{ref}:{destination}" for ref, destination in sorted(destinations.items())],
            ], snapshot.remote_url)
        self._ensure_full_history()
        fetched = {ref: self.run(["rev-parse", "--verify", destination]).strip()
                   for ref, destination in destinations.items()}
        if fetched != remote_refs:
            raise GitError("远程引用在检查期间发生变化，操作已取消；请刷新后重试。")
        return fetched

    def _delete_fetched_refs(
        self, snapshot: RemoteSyncSnapshot, remote_refs: Dict[str, str], namespace: str,
    ) -> None:
        for ref in remote_refs:
            self.run(["update-ref", "-d", namespace + "/" + ref[len("refs/"):]], check=False)

    def _origin_tracking_refs(self) -> Dict[str, str]:
        refs = {}
        for line in self.run([
            "for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/remotes/origin/",
        ]).splitlines():
            parts = line.split()
            if len(parts) == 2:
                refs[parts[0]] = parts[1]
        return refs

    def _refresh_tracking_refs(
        self, desired: Dict[str, str], rebuild_bases: bool = False,
        snapshot: Optional[RemoteSyncSnapshot] = None,
    ) -> None:
        if snapshot is not None:
            desired = self._sync_refs(snapshot, desired)
        heads = {ref[len("refs/heads/"):]: oid for ref, oid in desired.items() if ref.startswith("refs/heads/")}
        for ref in self._origin_tracking_refs():
            if snapshot is not None and snapshot.scope == "branch" and ref != "refs/remotes/origin/" + snapshot.branch_ref[len("refs/heads/"):]:
                continue
            if ref[len("refs/remotes/origin/"):] not in heads:
                self.run(["update-ref", "-d", ref])
        for name, oid in heads.items():
            self._set_upstream(name, oid)
            if rebuild_bases:
                self.run(["config", "--local", "--unset-all", f"branch.{name}.codeVersionManagerBase"], check=False)
        if "main" in heads:
            self.run(["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"])

    def _replace_managed_refs(self, before: Dict[str, Optional[str]], after: Dict[str, Optional[str]]) -> None:
        commands = ["option no-deref"]
        oid_length = next((len(oid) for refs in (before, after) for oid in refs.values() if oid), 40)
        for ref in sorted(set(before) | set(after)):
            old, new = before.get(ref), after.get(ref)
            if old is None and new is None:
                commands.append(f"verify {ref} {'0' * oid_length}")
            elif new is None:
                commands.append(f"delete {ref} {old}")
            elif old is None:
                commands.append(f"create {ref} {new}")
            elif old == new:
                commands.append(f"verify {ref} {old}")
            else:
                commands.append(f"update {ref} {new} {old}")
        if len(commands) > 1:
            self.run(["update-ref", "--stdin"], input="\n".join(commands) + "\n")

    @contextmanager
    def _after_ref_change(self, action: str, refs: Dict[str, Optional[str]], recovery: str = ""):
        """Describe committed effects when subsequent local bookkeeping fails."""
        try:
            yield
        except Exception as error:
            actual = "\n".join(f"{ref}：{oid or '已删除'}" for ref, oid in sorted(refs.items()))
            location = recovery or "本次操作没有独立恢复点，请按以上对象 OID 核对。"
            raise GitError(f"{action}已完成，但后续元数据或生成文件刷新失败：{error}\n"
                           f"已完成的引用：\n{actual}\n恢复位置：{location}\n"
                           "请修复后刷新或重新切换当前分支；无需重复执行已完成的操作。") from error

    def sync_local_from_remote(
        self, snapshot: RemoteSyncSnapshot, status: RemoteSyncStatus,
    ) -> str:
        if not status.can_sync_local:
            raise GitError(status.local_message or "远程覆盖预检查未通过，请刷新。")
        self._validate_sync_confirmation(snapshot, status)
        before = self._local_refs()
        remote = self._remote_refs(snapshot.remote_url)
        self._validate_sync_source(snapshot, remote, before, "远程")
        selected_before = self._sync_refs(snapshot, before)
        selected_after = self._sync_refs(snapshot, remote)
        desired = {ref: oid for ref, oid in before.items() if ref not in selected_before}
        desired.update(selected_after)
        if self._remarks_only(snapshot, before, remote):
            namespace = self._recovery_namespace("pull")
            incoming = {ref: oid for ref, oid in selected_after.items() if remark_version(ref) is not None}
            self._fetch_remote_refs(snapshot, incoming, namespace + "/incoming")
            self._save_recovery_refs(namespace, {
                ref: oid for ref, oid in selected_before.items() if remark_version(ref) is not None
            }, "before")
            backup = self._save_metadata_recovery(namespace)
            self._validate_sync_confirmation(snapshot, status)
            self._replace_managed_refs(selected_before, selected_after)
            with self._after_ref_change("本地备注覆盖", selected_after, f"{namespace}/before；{backup}"):
                self._delete_fetched_refs(snapshot, incoming, namespace + "/incoming")
            return f"本地版本备注已按远程覆盖。引用恢复点：{namespace}/before；恢复资料：{backup}。"
        self._validate_generated_files()
        current_snapshot = RemoteSyncSnapshot(snapshot.remote_url, snapshot.branch_ref, tuple(sorted(before.items())), snapshot.scope)
        target = self._assert_sync_worktrees(current_snapshot, desired)
        namespace = self._recovery_namespace("pull")
        self._fetch_remote_refs(snapshot, selected_after, namespace + "/incoming")
        self._validate_sync_confirmation(snapshot, status)
        self._validate_generated_files(desired[target])
        backup = self._save_metadata_recovery(namespace)
        self._save_recovery_refs(namespace, selected_before, "before")
        for ref, oid in self._origin_tracking_refs().items():
            if snapshot.scope == "branch" and ref != "refs/remotes/origin/" + snapshot.branch_ref[len("refs/heads/"):]:
                continue
            self.run(["update-ref", namespace + "/before/" + ref[len("refs/"):], oid])
        old_head = self.run(["rev-parse", "--verify", "HEAD"], check=False).strip()
        dirty = self._user_status()
        if dirty and not old_head:
            raise GitError(f"尚无提交的工作区存在文件，请先移走或保存后同步。恢复资料：{backup}")
        # Record ignored collisions before stash restores the old .gitignore.
        ignored = self._ignored_path_conflicts(desired[target])
        # Verify the fallback main without rewriting it when the current branch was deleted remotely.
        if target != snapshot.branch_ref and snapshot.scope == "branch":
            selected_before[target] = selected_after[target] = desired[target]
        with self._generated_file_transition(desired[target]) as transition:
            stash_ref = None
            if dirty:
                self.run(["stash", "push", "--include-untracked", "--message", f"同步恢复点 {namespace}"])
                stash = self.run(["rev-parse", "--verify", "refs/stash"]).strip()
                stash_ref = namespace + "/before/worktree"
                self.run(["update-ref", stash_ref, stash])
                # Source edits now belong to the recovery stash. On a later
                # failure restore the clean post-stash index, ready for apply.
                transition["index"] = self._git_path("index").read_bytes()
            self.last_local_sync_stash_ref = stash_ref
            self._move_ignored_conflicts(ignored, backup)
            applied = False
            try:
                self._validate_sync_confirmation(snapshot, status)
                self._assert_sync_worktrees(current_snapshot, desired)
                if old_head:
                    self.run(["switch", "--detach", "--no-overwrite-ignore", old_head])
                self._replace_managed_refs(selected_before, selected_after)
                applied = True
                if old_head:
                    self.run(["switch", "--no-guess", "--no-overwrite-ignore", target[len("refs/heads/"):]])
                else:
                    self.run(["read-tree", "--reset", "-u", desired[target]])
                    self.run(["symbolic-ref", "HEAD", target])
            except GitError as error:
                try:
                    if applied:
                        self._replace_managed_refs(selected_after, selected_before)
                    if old_head:
                        self.run(["switch", "--detach", "--no-overwrite-ignore", old_head])
                    self.run(["symbolic-ref", "HEAD", snapshot.branch_ref])
                except GitError:
                    pass  # Never overwrite concurrent changes to force a rollback.
                raise GitError(f"远程覆盖本地未完成：{error}\n引用恢复点：{namespace}/before\n配置和元数据：{backup}\n工作区恢复点：{stash_ref or '无'}") from error
        completed_refs = {**{ref: f"已删除（原 OID：{oid}）" for ref, oid in selected_before.items()
                             if ref not in selected_after}, **selected_after}
        with self._after_ref_change("本地覆盖", completed_refs, f"{namespace}/before；{backup}"):
            for ref in sorted(set(selected_before) | set(selected_after)):
                if ref.startswith("refs/heads/") and ref not in desired:
                    self.run(["config", "--local", "--remove-section", "branch." + ref[len("refs/heads/"):]], check=False)
                if ref.startswith("refs/tags/") and before.get(ref) != desired.get(ref):
                    (self.metadata_path / MANIFEST_DIRECTORY / (ref[len("refs/tags/"):] + MANIFEST_SUFFIX)).unlink(missing_ok=True)
            self._refresh_tracking_refs(remote, rebuild_bases=True, snapshot=snapshot)
            self._write_changelog(None)
            self.remember_working_branch()
            self._delete_fetched_refs(snapshot, self._sync_refs(snapshot, remote), namespace + "/incoming")
            self.refresh_workspace_generated_files()
        message = f"本地{self._sync_scope_label(snapshot)}已按远程覆盖。引用恢复点：{namespace}/before；配置、版本清单和 CHANGELOG：{backup}。"
        if target != snapshot.branch_ref:
            message += "原工作分支已被来源端删除，当前已转到 main。"
        if stash_ref:
            message += f"\n未提交修改和未跟踪文件保存在 {stash_ref}。"
        if ignored:
            message += f"\n可能被覆盖的忽略文件保存在 {backup / 'ignored-worktree'}。"
        return message

    def restore_local_sync_changes(self) -> str:
        stash_ref = self.last_local_sync_stash_ref
        if not stash_ref or not self.run(["rev-parse", "--verify", stash_ref], check=False).strip():
            raise GitError("没有可恢复的同步前工作区修改。")
        self.run(["stash", "apply", "--index", stash_ref])
        self.last_local_sync_stash_ref = None
        return "同步前的未提交修改和未跟踪文件已恢复到当前工作区；恢复点仍保留。"

    def sync_remote_from_local(
        self, snapshot: RemoteSyncSnapshot, status: RemoteSyncStatus,
    ) -> str:
        if not status.can_sync_remote:
            raise GitError(status.remote_message or "远程覆盖预检查未通过，请刷新状态并检查权限或仓库规则。")
        self._validate_sync_confirmation(snapshot, status)
        remote = self._remote_refs(snapshot.remote_url)
        local = self._local_refs()
        remarks_only = self._remarks_only(snapshot, local, remote)
        if not remarks_only:
            self._validate_generated_files()
        desired = self._sync_refs(snapshot, local)
        self._validate_sync_source(snapshot, local, remote, "本地")
        namespace = self._recovery_namespace("push")
        selected_remote = self._sync_refs(snapshot, remote)
        fetched = self._fetch_remote_refs(snapshot, selected_remote, namespace + "/incoming")
        self._save_recovery_refs(namespace, fetched, "before")
        backup = self._save_metadata_recovery(namespace)
        self._validate_sync_confirmation(snapshot, status)
        self._run_remote(self._push_ref_differences(snapshot, remote), snapshot.remote_url)
        actual = self._remote_refs(snapshot.remote_url)
        if self._sync_refs(snapshot, actual) != desired:
            raise GitError(f"推送后远程状态又发生变化，请刷新；远程旧引用恢复点：{namespace}/before。")
        completed_refs = {**{ref: f"已删除（原 OID：{oid}）" for ref, oid in selected_remote.items()
                             if ref not in desired}, **desired}
        with self._after_ref_change("远程覆盖", completed_refs, f"{namespace}/before；{backup}"):
            if not remarks_only:
                self._refresh_tracking_refs(actual, snapshot=snapshot)
            self._delete_fetched_refs(snapshot, selected_remote, namespace + "/incoming")
            if remarks_only:
                return f"远程版本备注已按本地覆盖。远程旧引用：{namespace}/before；恢复资料：{backup}。"
            self.refresh_workspace_generated_files()
        return f"远程{self._sync_scope_label(snapshot)}已按本地覆盖。远程旧引用：{namespace}/before；本地配置备份：{backup}。"

    def current_branch(self) -> Optional[str]:
        branch = self.run(["symbolic-ref", "--quiet", "--short", "HEAD"], check=False).strip()
        return branch or None

    def _git_path(self, name: str) -> Path:
        return self.path / self.run(["rev-parse", "--git-path", name]).strip()

    def _assert_no_operation(self) -> None:
        if any(self._git_path(name).exists() for name in (
            "MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer",
        )):
            raise GitError("Git 有未完成的合并、变基或提交操作，请先完成或取消。")
        if (self.metadata_path / "merge.json").is_file():
            raise GitError("正在进行手动合并，请先完成或取消合并。")

    def _assert_clean(self, target: Optional[str] = None) -> None:
        self._assert_no_operation()
        self._validate_generated_files(target)
        if self._user_status():
            raise GitError("工作区有尚未发布的修改（包括暂存内容和未跟踪文件），请先处理。")
        if target:
            conflicts = self._ignored_path_conflicts(target)
            if conflicts:
                raise GitError("目标提交会覆盖被忽略的文件，请先移走或备份：\n" + "\n".join(conflicts))

    def _validate_branch_name(self, name: str) -> None:
        if not name or name == "HEAD" or name.startswith("-"):
            raise GitError("分支名称无效。")
        self.run(["check-ref-format", "refs/heads/" + name])

    def local_branches(self) -> List[BranchInfo]:
        current = self.current_branch()
        branches = [
            BranchInfo(ref[len("refs/heads/"):], "local", oid, ref == f"refs/heads/{current}")
            for ref, oid in self._local_refs().items() if ref.startswith("refs/heads/")
        ]
        if current and not any(branch.current for branch in branches):
            branches.append(BranchInfo(current, "local", "", True))
        return sorted(branches, key=lambda branch: branch.name)

    def remote_branches(self) -> List[BranchInfo]:
        remote_url = self._sync_target()
        return sorted([
            BranchInfo(ref[len("refs/heads/"):], "remote", oid)
            for ref, oid in self._remote_refs(remote_url).items() if ref.startswith("refs/heads/")
        ], key=lambda branch: branch.name)

    def remember_working_branch(self) -> None:
        branch = self.current_branch()
        if branch and self.last_working_branch() != branch:
            self.run(["config", "--local", "codeversionmanager.lastWorkingBranch", branch])

    def last_working_branch(self) -> Optional[str]:
        return self.run(["config", "--local", "--get", "codeversionmanager.lastWorkingBranch"], check=False).strip() or None

    def formal_releases(self) -> List[VersionTagInfo]:
        """Formal labels on main, newest version first."""
        main = self._local_refs().get("refs/heads/main")
        if not main:
            return []
        self._ensure_full_history()
        return [tag for tag in self.version_tags(all_versions=True)
                if tag.owner is None and self._contains_commit(tag.commit, main)]

    def branch_base(self, name: Optional[str] = None) -> str:
        name = name or self.current_branch()
        self._ensure_full_history()
        refs = self._local_refs()
        head = refs.get(f"refs/heads/{name}")
        main = refs.get("refs/heads/main")
        if not name or name == "main" or not head or not main:
            raise GitError("无法确认开发分支基线，请先同步仓库，再从 main 的正式版本创建分支。")
        if not self.run(["merge-base", head, main], check=False).strip():
            raise GitError("开发分支与 main 没有共同历史；请先选择准本进行整仓同步，再检查或重新创建分支。")
        bases = set()
        for ref, oid in refs.items():
            parsed = parse_version_tag(ref)
            if parsed and parsed[0] == name:
                commit = self.run(["rev-parse", f"{oid}^{{commit}}"]).strip()
                if not self._contains_commit(commit, head):
                    raise GitError(f"{name} 的预发布标签不在当前分支历史中，请先检查标签或整仓同步。")
                bases.add(parsed[1].split("-beta.", 1)[0])
        if len(bases) > 1:
            raise GitError(f"{name} 存在多套 beta 基线（{'、'.join(sorted(bases))}）；旧版本仍可查看，请从 main 正式版本新建分支继续开发。")
        cached = self.run(["config", "--local", "--get", f"branch.{name}.codeVersionManagerBase"], check=False).strip()
        base = next(iter(bases), cached)
        if cached and bases and cached != base:
            raise GitError(f"{name} 的 beta 基线与创建记录不一致，请检查旧标签或从 main 正式版本新建分支。")
        if not base:
            # A newly imported branch with no beta labels still starts at a
            # formal release on its first-parent chain. Never use global max.
            by_commit = {}
            for tag in self.formal_releases():
                by_commit.setdefault(tag.commit, []).append(tag.name)
            for commit in self.run(["rev-list", "--first-parent", head]).splitlines():
                if commit in by_commit:
                    candidates = by_commit[commit]
                    if len(candidates) != 1:
                        raise GitError(f"{name} 的创建点有多个正式标签，无法唯一恢复基线；请从明确的 main 正式版本新建分支。")
                    base = candidates[0]
                    break
        oid = refs.get(f"refs/tags/{base}") if base else None
        if not oid or not VERSION_PATTERN.fullmatch(base):
            raise GitError(f"无法确认 {name} 的正式版本基线；请从 main 的正式版本新建分支。")
        commit = self.run(["rev-parse", f"{oid}^{{commit}}"]).strip()
        if not self._contains_commit(commit, head) or not self._contains_commit(commit, main):
            raise GitError(f"{name} 的基线 {base} 与当前正式标签历史不一致；请先检查或整仓同步。")
        return base

    def create_branch(self, name: str, base_version: Optional[str] = None) -> str:
        if self.current_branch() != "main":
            raise GitError("只能在当前检出的 main 分支上新建开发分支。")
        self._validate_branch_name(name)
        if name == "main" or any(branch.name == name for branch in self.local_branches()):
            raise GitError(f"本地分支 {name} 已存在或是保留名称。")
        if any(self._owned_ref(ref, name) for ref in self._local_refs()):
            raise GitError("此名称仍有预发布标签，请使用新分支名或先清理旧分支版本。")
        releases = self.formal_releases()
        base_version = base_version or (releases[0].name if releases else None)
        base = next((tag for tag in releases if tag.name == base_version), None)
        if base is None:
            raise GitError("请选择 main 历史中的正式版本；尚无正式版本时请先在 main 发布。")
        self._assert_clean(base.commit)
        self._switch_generated(["switch", "--no-overwrite-ignore", "--no-track", "-c", name, base.commit], base.commit)
        self.run(["config", "--local", f"branch.{name}.codeVersionManagerBase", base.name])
        self.remember_working_branch()
        self.refresh_workspace_generated_files()
        return f"已从 {base.name} 创建并切换到 {name}；beta 基线固定，不会随 main 后续发布改变。"

    def switch_branch(self, name: str, source: str = "local", expected_oid: Optional[str] = None) -> str:
        self._validate_branch_name(name)
        existing = next((branch for branch in self.local_branches() if branch.name == name), None)
        if existing and existing.current:
            self.refresh_workspace_generated_files()
            return f"当前已在 {name}。"
        if existing:
            self._assert_clean(existing.oid)
            self._switch_generated(["switch", "--no-guess", "--no-overwrite-ignore", "--", name], existing.oid)
        elif source == "remote":
            self._assert_clean()
            remote_url = self._sync_target()
            incoming = f"refs/code-version-manager/branch-import/{uuid.uuid4().hex}"
            try:
                self._run_remote([
                    "fetch", "--no-tags", "--refmap=", "--no-recurse-submodules", remote_url,
                    f"refs/heads/{name}:{incoming}",
                ], remote_url)
                oid = self.run(["rev-parse", "--verify", incoming]).strip()
                if expected_oid and oid != expected_oid:
                    raise GitError("远程分支已变化，请刷新后重试。")
                remote_refs = self._remote_refs(remote_url)
                if remote_refs.get(f"refs/heads/{name}") != oid:
                    raise GitError("远程分支在读取期间发生变化，请刷新后重试。")
                baselines = {
                    ref: tag_oid for ref, tag_oid in remote_refs.items()
                    if ref.startswith("refs/tags/") and (parsed := parse_version_tag(ref)) and parsed[0] in (None, name)
                }
                self._ensure_objects(remote_url, baselines)
                baselines = {
                    ref: tag_oid for ref, tag_oid in baselines.items()
                    if self._contains_commit(
                        self.run(["rev-parse", "--verify", f"{tag_oid}^{{commit}}"]).strip(), oid,
                    )
                }
                remarks = {ref: note_oid for ref, note_oid in remote_refs.items()
                           if self._owned_remark_ref(ref, name)
                           and "refs/tags/" + remark_version(ref) in baselines}
                self._ensure_objects(remote_url, remarks)
                for note_oid in remarks.values():
                    self._remark_contents(note_oid)
                local_refs = self._local_refs()
                for ref, tag_oid in baselines.items():
                    if ref in local_refs and local_refs[ref] != tag_oid:
                        label = ref[len("refs/tags/"):]
                        raise GitError(f"版本标签 {label} 与远程不同，请先处理标签冲突。")
                if self._sync_target() != remote_url or self._remote_refs(remote_url) != remote_refs:
                    raise GitError("远程分支或正式标签在读取期间发生变化，请刷新后重试。")
                self._assert_clean(oid)
                for ref, tag_oid in {**baselines, **remarks}.items():
                    if ref not in local_refs:
                        self.run(["update-ref", ref, tag_oid, "0" * len(tag_oid)])
                self._switch_generated(["switch", "--no-overwrite-ignore", "--no-track", "-c", name, oid], oid)
                self._set_upstream(name, oid)
            finally:
                self.run(["update-ref", "-d", incoming], check=False)
        else:
            raise GitError(f"本地分支 {name} 不存在。")
        self.remember_working_branch()
        self.refresh_workspace_generated_files()
        return f"已切换到 {name}。"

    def _set_upstream(self, branch: str, oid: str) -> None:
        self.run(["update-ref", f"refs/remotes/origin/{branch}", oid])
        self.run(["config", "--local", f"branch.{branch}.remote", "origin"])
        self.run(["config", "--local", f"branch.{branch}.merge", f"refs/heads/{branch}"])

    def merge_state(self) -> MergeState:
        path = self.metadata_path / "merge.json"
        active = os.path.lexists(str(path))
        if not active:
            return MergeState(False, "", (), "", False, False)
        try:
            record = self._read_merge_record()
        except GitError as error:
            return MergeState(True, "", (), str(error), True, False)
        closed = record["tool_closed"]
        return MergeState(True, record["source"], (), record.get("notice", ""),
                          closed, bool(closed and record.get("output_signature")))

    @staticmethod
    def _valid_oid(value) -> bool:
        return isinstance(value, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None

    @classmethod
    def _valid_record_refs(cls, refs) -> bool:
        return (isinstance(refs, list) and bool(refs)
                and all(isinstance(item, (list, tuple)) and len(item) == 2
                        and isinstance(item[0], str) and item[0].startswith("refs/")
                        and not any(ord(char) <= 32 for char in item[0])
                        and cls._valid_oid(item[1]) for item in refs)
                and len({item[0] for item in refs}) == len(refs))

    def _read_merge_record(self) -> dict:
        message = "手动合并记录不可用；请备份对比副本后取消并重新开始。"
        try:
            path = self.metadata_path / "merge.json"
            descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError("file type")
                record = json.load(handle)
            if (not isinstance(record, dict) or type(record.get("schema")) is not int or record["schema"] != 1
                    or type(record.get("tool_closed")) is not bool
                    or any(not isinstance(record.get(key), str) or not record[key]
                           for key in ("source", "source_tag", "target_version", "original_branch", "comparison_session"))
                    or not re.fullmatch(r"[0-9a-f]{32}", record["comparison_session"])
                    or any(not self._valid_oid(record.get(key)) for key in ("source_oid", "target_oid", "original_head"))
                    or not self._valid_record_refs(record.get("local_refs"))
                    or not isinstance(record.get("notice", ""), str)
                    or ("output_signature" in record and (not isinstance(record["output_signature"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", record["output_signature"])))):
                raise ValueError("fields")
            parsed = parse_version_tag(record["source_tag"])
            if (record["source"] == "main" or not parsed or parsed[0] != record["source"]
                    or not VERSION_PATTERN.fullmatch(record["target_version"])):
                raise ValueError("versions")
            self._validate_branch_name(record["source"])
            self._validate_branch_name(record["original_branch"])
            return record
        except (OSError, ValueError, TypeError, GitError) as error:
            raise GitError(message) from error

    def _assert_branch_not_in_other_worktree(self, name: str) -> None:
        worktree = ""
        for line in self.run(["worktree", "list", "--porcelain"]).splitlines():
            if line.startswith("worktree "):
                worktree = line[len("worktree "):]
            elif line == f"branch refs/heads/{name}" and Path(worktree).resolve() != self.path:
                raise GitError(f"分支 {name} 正在另一个工作区使用，请先在那里处理。")

    def plan_merge(self, source: str) -> BranchMergePlan:
        self._validate_branch_name(source)
        self._assert_clean()
        self._ensure_full_history()
        if not self.current_branch():
            raise GitError("请先返回工作分支，再开始手动合并。")
        if source == "main":
            raise GitError("请选择需要合并的开发分支。")
        refs = self._local_refs()
        if not all(f"refs/heads/{name}" in refs for name in ("main", source)):
            raise GitError("main 和来源分支必须先存在于本地，请先整仓同步或创建分支。")
        for name in ("main", source):
            self._assert_branch_not_in_other_worktree(name)
        self.branch_base(source)
        previews = [tag for tag in self.version_tags(all_versions=True) if tag.owner == source]
        if not previews:
            raise GitError("来源分支尚无已发布 beta，请先发布预发布版本。")
        latest = previews[0]
        source_oid = refs[f"refs/heads/{source}"]
        if latest.commit != source_oid:
            raise GitError(f"{source} 有晚于最新 beta 或未被其包含的提交，请先发布新的 beta，再合并。")
        releases = self.formal_releases()
        target = releases[0] if releases else None
        if target is None or target.commit != refs["refs/heads/main"]:
            raise GitError("main 有尚未发布的提交或缺少正式版本；请先发布正式版本，再开始下一次合并。")
        if not self.run(["merge-base", latest.commit, target.commit], check=False).strip():
            raise GitError("所选 beta 与 main 没有共同历史，请先检查或整仓同步，不能开始手动合并。")
        return BranchMergePlan(source, latest.name, latest.commit, target.name, target.commit, tuple(sorted(refs.items())))

    def merge_to_main(
        self, source: str, expected: Optional[BranchMergePlan] = None,
    ) -> MergeComparisonSession:
        plan = self.plan_merge(source)
        if expected is not None and plan != expected:
            raise GitError("合并确认后分支或版本标签已变化，请重新查看合并清单。")
        before = dict(plan.local_refs)
        if tuple(sorted(self._local_refs().items())) != plan.local_refs:
            raise GitError("合并确认后分支或版本标签已变化，请重新查看合并清单。")
        current_branch = self.current_branch()
        current_head = self.run(["rev-parse", "--verify", "HEAD"], check=False).strip()
        session = MergeComparisonSession(uuid.uuid4().hex, display_version(plan.source_tag))
        self.metadata_path.mkdir(parents=True, exist_ok=True)
        record = {
            "schema": 1, "source": plan.source, "source_tag": plan.source_tag,
            "source_oid": plan.source_oid, "target_oid": plan.target_oid,
            "target_version": plan.target_version, "local_refs": list(plan.local_refs),
            "original_branch": current_branch, "original_head": current_head,
            "comparison_session": session.session_id, "tool_closed": False,
        }
        self._write_review_json(self.metadata_path / "merge.json", record)
        try:
            self.prepare_merge_comparison()
        except Exception:
            (self.metadata_path / "merge.json").unlink(missing_ok=True)
            self._remove_review_session(self.metadata_path / "merge-review" / session.session_id)
            try:
                (self.metadata_path / "merge-review").rmdir()
                self.metadata_path.rmdir()
            except OSError:
                pass
            raise
        return session

    def complete_merge(self, delete_source: bool = True) -> str:
        self._validate_generated_files("refs/heads/main")
        if not self.merge_state().ready:
            raise GitError("请先关闭对比工具，确认对比结果后完成合并。")
        record = self._merge_review_record()
        session = MergeComparisonSession(record["comparison_session"], display_version(record["source_tag"]))
        result = self.merge_comparison_result(session)
        if result.output_signature != record.get("output_signature"):
            raise GitError("对比工具关闭后编辑副本又发生变化，请重新打开并确认。")
        root, data = self._review_session_data(session)
        before_refs = dict(record["local_refs"])
        paths = [path for path, _action in result.changes]
        for name in ("main", record["source"]):
            self._assert_branch_not_in_other_worktree(name)
        collisions = self._ignored_path_conflicts(record["target_oid"])
        if collisions:
            raise GitError("切换 main 会覆盖被忽略的文件，请先移走或备份：\n" + "\n".join(collisions))
        ensure_git_identity(self)
        recovery = self._recovery_namespace("manual-merge")
        self._save_recovery_refs(recovery, before_refs, "before")
        backup_root = self._save_metadata_recovery(recovery)
        record["delete_recovery"] = recovery
        backup = backup_root / "writeback" / uuid.uuid4().hex
        backup.mkdir(parents=True)
        self._write_review_json(backup / "merge.json", record)
        # Prepare the ordinary single-parent commit without changing HEAD or the
        # real index.  Publish main and optional deletions in one checked batch.
        with tempfile.TemporaryDirectory(prefix="manual-commit-", dir=self.metadata_path) as temporary:
            environment = os.environ.copy()
            environment["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
            self.run(["read-tree", record["target_oid"]], env=environment)
            entries = []
            for path, action in result.changes:
                if action == "删除":
                    entries.append("0 " + "0" * 40 + "\t" + path)
                else:
                    contents = self._review_path(root / "main", path).read_bytes()
                    oid = self.run_bytes(["hash-object", "-w", "--stdin"], input=contents).decode("ascii").strip()
                    mode = "100755" if data["write_modes"][path] & 0o111 else "100644"
                    entries.append(f"{mode} {oid}\t{path}")
            if entries:
                self.run(["update-index", "-z", "--index-info"], input="\0".join(entries) + "\0", env=environment)
            tree = self.run(["write-tree"], env=environment).strip()
            commit = self.run(["commit-tree", tree, "-p", record["target_oid"], "-m",
                               f"Manually integrate {record['source']} into main"], env=environment).strip()
        if self.merge_comparison_result(session) != result:
            raise GitError("准备提交期间对比结果发生变化，未写回 main。")
        desired = dict(before_refs)
        desired["refs/heads/main"] = commit
        deleted = {}
        if delete_source:
            deleted = {ref: oid for ref, oid in before_refs.items()
                       if ref == f"refs/heads/{record['source']}" or self._owned_ref(ref, record["source"])
                       or self._owned_remark_ref(ref, record["source"])}
            desired = {ref: oid for ref, oid in desired.items() if ref not in deleted}
        original_branch = record["original_branch"]
        before_files, written = {}, {}
        applied = False
        try:
            if self.current_branch() != "main":
                self._switch_generated(["switch", "--no-guess", "--no-overwrite-ignore", "--", "main"], "refs/heads/main")
            if (self._local_refs() != before_refs or self._user_status()):
                raise GitError("写回前分支引用或 main 工作区发生变化。")
            for path in paths:
                actual = self._review_file_state(self.path, path)
                if not self._review_same_content(actual, data["right"].get(path)):
                    raise GitError(f"main 文件在写回前发生变化：{path}")
                before_files[path] = actual
                if actual:
                    destination = self._review_path(backup, path)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(self._review_path(self.path, path), destination)
            self._write_review_json(backup / "state.json", before_files)
            for path, action in result.changes:
                if self._review_file_state(self.path, path) != before_files[path]:
                    raise GitError(f"写回期间 main 文件被其他程序修改：{path}")
                target = self._review_path(self.path, path)
                if action == "删除":
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    self._atomic_review_copy(self._review_path(root / "main", path), target, data["write_modes"][path])
                written[path] = self._review_file_state(self.path, path)
            left, right = self._validate_review_output(root, data)
            signature = hashlib.sha256(json.dumps([data, left, right], sort_keys=True,
                                                  ensure_ascii=False).encode("utf-8")).hexdigest()
            if signature != result.output_signature:
                raise GitError("写回期间编辑副本发生变化。")
            if any(self._review_file_state(self.path, path) != state for path, state in written.items()):
                raise GitError("写回期间 main 文件发生变化。")
            for name in ("main", record["source"]):
                self._assert_branch_not_in_other_worktree(name)
            self._replace_managed_refs(before_refs, desired)
            applied = True
            self.run(["read-tree", commit])
        except (GitError, OSError) as error:
            if not applied:
                for path, state in reversed(list(written.items())):
                    try:
                        if self._review_file_state(self.path, path) == state:
                            target = self._review_path(self.path, path)
                            if before_files[path] is None:
                                target.unlink(missing_ok=True)
                            else:
                                self._atomic_review_copy(self._review_path(backup, path), target, before_files[path]["mode"])
                    except (GitError, OSError):
                        pass
                if original_branch != "main" and self.current_branch() == "main":
                    self.run(["switch", "--no-guess", "--no-overwrite-ignore", "--", original_branch], check=False)
            else:
                # Refs already contain the completed result; retain its recovery
                # record rather than claiming cancellation can undo the commit.
                record["completed_commit"] = commit
                self._write_review_json(backup / "merge.json", record)
                (self.metadata_path / "merge.json").unlink(missing_ok=True)
            raise GitError(f"手动合并{'引用已完成，提交 OID：' + commit if applied else '写回未完成，已尝试恢复'}；"
                           f"对比副本：{root}；恢复资料：{backup}；引用恢复点：{recovery}/before\n{error}") from error
        message = "合并结果已保存为 main 的普通提交；尚未发布，也未创建标签。"
        try:
            (self.metadata_path / "merge.json").unlink(missing_ok=True)
            if delete_source:
                self._remove_branch_metadata(record["source"], deleted)
                message += f"已删除本地 {record['source']} 及其全部 beta 标签；远程分支及 beta 标签可在“删除分支”中单独确认删除。"
            self.remember_working_branch()
            self.refresh_workspace_generated_files()
        except (GitError, OSError) as error:
            message += f"\n提交已完成，OID：{commit}；元数据清理未完成：{error}；恢复资料：{backup}；引用恢复点：{recovery}/before。无需重复合并。"
        try:
            self._remove_review_session(root)
        except OSError as error:
            message += f"\n提交已完成，OID：{commit}；对比副本清理失败：{error}；恢复资料：{backup}；副本：{root}。无需重复合并。"
        return message

    def abort_merge(self) -> str:
        if not self.merge_state().active and not self._git_path("MERGE_HEAD").exists():
            raise GitError("没有正在进行的合并。")
        if self._git_path("MERGE_HEAD").exists():
            self.run(["merge", "--abort"])
        try:
            record = self._read_merge_record()
            session_id = record["comparison_session"]
            self._review_session_data(MergeComparisonSession(session_id, ""))
        except GitError:
            session_id = ""
        if re.fullmatch(r"[0-9a-f]{32}", session_id):
            self._remove_review_session(self.metadata_path / "merge-review" / session_id)
        (self.metadata_path / "merge.json").unlink(missing_ok=True)
        try:
            (self.metadata_path / "merge-review").rmdir()
            self.metadata_path.rmdir()
        except OSError:
            pass
        message = "合并已取消；工作区、分支和标签未更改。"
        if not session_id:
            message += f"记录损坏，无法确认归属的对比副本已保留，请备份核对：{self.metadata_path / 'merge-review'}"
        return message

    def _merge_review_record(self) -> dict:
        record = self._read_merge_record()
        source = record.get("source", "")
        refs = self._local_refs()
        expected_refs = {ref: oid for ref, oid in record.get("local_refs", [])}
        tag_oid = self.run([
            "rev-parse", "--verify", f"refs/tags/{record.get('source_tag', '')}^{{commit}}",
        ], check=False).strip()
        if (not source or not expected_refs or refs != expected_refs
                or refs.get("refs/heads/main") != record.get("target_oid")
                or refs.get(f"refs/heads/{source}") != record.get("source_oid")
                or tag_oid != record.get("source_oid")):
            raise GitError("手动合并期间分支或标签引用已变化；请备份对比副本后取消并重新确认。")
        if (self.current_branch() != record.get("original_branch")
                or self.run(["rev-parse", "--verify", "HEAD"], check=False).strip() != record.get("original_head")
                or self._user_status()):
            raise GitError("手动合并期间工作区或检出分支已变化；请保存修改后取消并重新开始。")
        if self._git_path("MERGE_HEAD").exists():
            raise GitError("检测到其他 Git 合并操作；请先处理该操作。")
        return record

    @staticmethod
    def _review_path(root: Path, relative: str) -> Path:
        parts = relative.split("/")
        if (not relative or relative.startswith("/") or any(
                part in ("", ".", "..") or part.lower() == ".git" for part in parts)):
            raise GitError(f"合并对比包含不安全路径：{relative}")
        if root.is_symlink():
            raise GitError("合并对比目录不能是符号链接。")
        current = root
        for part in parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise GitError(f"路径经过符号链接，不能用于合并写回：{relative}")
        return root.joinpath(*parts)

    @classmethod
    def _review_file_state(cls, root: Path, relative: str) -> Optional[dict]:
        path = cls._review_path(root, relative)
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            return {"kind": "link", "target": os.readlink(path), "mode": mode}
        if stat.S_ISDIR(info.st_mode):
            return {"kind": "directory", "mode": mode}
        if not stat.S_ISREG(info.st_mode):
            return {"kind": "special", "mode": mode}
        digest = hashlib.sha256()
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise GitError(f"文件类型在读取期间变化，已停止对比：{relative}")
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"kind": "file", "sha256": digest.hexdigest(), "mode": mode}

    @classmethod
    def _review_tree_state(cls, root: Path) -> Dict[str, dict]:
        if root.is_symlink() or not root.is_dir():
            raise GitError("合并对比目录已被替换，已停止写回。")
        result = {}
        for directory, directories, filenames in os.walk(root, followlinks=False):
            for name in sorted(directories + filenames):
                relative = (Path(directory) / name).relative_to(root).as_posix()
                result[relative] = cls._review_file_state(root, relative)
        return result

    @staticmethod
    def _review_same_content(first: Optional[dict], second: Optional[dict]) -> bool:
        if first is None or second is None:
            return first == second
        return ({key: value for key, value in first.items() if key != "mode"}
                == {key: value for key, value in second.items() if key != "mode"})

    @staticmethod
    def _write_review_json(path: Path, data: dict) -> None:
        temporary = path.with_name(path.name + ".new")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)

    def _review_git_files(self, reference: str) -> Dict[str, Tuple[str, bytes]]:
        entries = []
        for item in self.run(["ls-tree", "-r", "-z", reference]).split("\0"):
            if item:
                metadata, name = item.split("\t", 1)
                mode, kind, oid = metadata.split()
                self._review_path(self.path, name)
                entries.append((name, mode, kind, oid))
        ids = sorted({oid for _name, _mode, kind, oid in entries if kind == "blob"})
        blobs = {}
        if ids:
            raw = self.run_bytes(["cat-file", "--batch"], input=("\n".join(ids) + "\n").encode("ascii"))
            offset = 0
            for oid in ids:
                end = raw.index(b"\n", offset)
                header = raw[offset:end].split()
                if len(header) != 3 or header[1] != b"blob":
                    raise GitError("无法读取完整版本文件，已停止合并对比。")
                size = int(header[2])
                offset = end + 1
                blobs[oid] = raw[offset:offset + size]
                offset += size + 1
        return {name: (mode, blobs[oid] if kind == "blob" else oid.encode("ascii"))
                for name, mode, kind, oid in entries}

    def _review_snapshot(self, paths: Sequence[str] = ()) -> dict:
        return {
            "refs": [list(item) for item in sorted(self._local_refs().items())],
            "branch": self.current_branch(),
            "head": self.run(["rev-parse", "--verify", "HEAD"], check=False).strip(),
            "index": self.run(["ls-files", "--stage", "-z"]),
            "status": self._user_status(),
        }

    def _review_session_data(self, session: MergeComparisonSession) -> Tuple[Path, dict]:
        if not re.fullmatch(r"[0-9a-f]{32}", session.session_id):
            raise GitError("合并对比会话标识无效，请重新打开对比。")
        root = self.metadata_path / "merge-review" / session.session_id
        if root.is_symlink() or root.parent.is_symlink():
            raise GitError("合并对比会话目录不可用。")
        try:
            descriptor = os.open(str(root / "session.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError("file type")
                data = json.load(handle)
        except (OSError, ValueError):
            raise GitError("合并对比会话记录不可用，已保存的副本请先手动备份。") from None
        try:
            if (not isinstance(data, dict) or data.get("id") != session.session_id
                    or not isinstance(data.get("source_label"), str)):
                raise ValueError("identity")
            for key in ("paths", "ignored_paths", "editable"):
                values = data.get(key)
                if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                    raise ValueError("paths")
                if len(set(values)) != len(values):
                    raise ValueError("duplicate paths")
                for value in values:
                    self._review_path(root, value)
            if (not set(data["editable"]).issubset(data["paths"])
                    or set(data["editable"]) & set(WORKSPACE_GENERATED_FILES)
                    or set(data["paths"]) & set(data["ignored_paths"])
                    or not isinstance(data.get("write_modes"), dict)
                    or set(data["write_modes"]) != set(data["editable"])
                    or any(type(mode) is not int or mode not in (0o644, 0o755)
                           for mode in data["write_modes"].values())):
                raise ValueError("editable")
            snapshot = data.get("snapshot")
            if (not isinstance(snapshot, dict) or not self._valid_record_refs(snapshot.get("refs"))
                    or not isinstance(snapshot.get("branch"), str) or not self._valid_oid(snapshot.get("head"))
                    or any(not isinstance(snapshot.get(key), str) for key in ("index", "status"))):
                raise ValueError("snapshot")
            for side in ("left", "right"):
                tree = data.get(side)
                if not isinstance(tree, dict):
                    raise ValueError("tree")
                for relative, info in tree.items():
                    self._review_path(root, relative)
                    if (not isinstance(info, dict) or info.get("kind") not in ("file", "directory", "link", "special")
                            or type(info.get("mode")) is not int or not 0 <= info["mode"] <= 0o7777):
                        raise ValueError("file state")
                    if info["kind"] == "file" and (not isinstance(info.get("sha256"), str)
                            or not re.fullmatch(r"[0-9a-f]{64}", info["sha256"])):
                        raise ValueError("hash")
                    if info["kind"] == "link" and not isinstance(info.get("target"), str):
                        raise ValueError("link")
        except (ValueError, TypeError, KeyError, AttributeError, GitError) as error:
            raise GitError("合并对比会话记录损坏，禁止提交及写回；请备份副本后取消。") from error
        return root, data

    @staticmethod
    def _remove_review_session(root: Path) -> None:
        if root.is_symlink() or root.parent.is_symlink() or not root.exists():
            return
        for directory, _directories, _filenames in os.walk(root, followlinks=False):
            path = Path(directory)
            if not path.is_symlink():
                path.chmod(0o755)
        shutil.rmtree(root, ignore_errors=True)

    def _gitignored_paths(self, root: Path, paths: Sequence[str]) -> set:
        git_directory = root / ".git"
        environment = os.environ.copy()
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        initialized = subprocess.run(
            ["git", "-C", str(root), "init", "-q"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=environment,
        )
        if initialized.returncode != 0:
            raise GitError(initialized.stderr.strip() or "无法读取版本中的 .gitignore 规则。")
        try:
            (git_directory / "info" / "exclude").write_text("", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(root), "config", "--local", "core.excludesFile", os.devnull],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
            )
            result = subprocess.run(
                ["git", "-C", str(root), "check-ignore", "--no-index", "--verbose", "--stdin", "-z"],
                input=("\0".join(paths) + ("\0" if paths else "")).encode("utf-8", "surrogateescape"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment,
            )
            if result.returncode not in (0, 1):
                message = result.stderr.decode("utf-8", errors="replace").strip()
                raise GitError(message or "无法读取版本中的 .gitignore 规则。")
            return ignored_paths_from_git(result.stdout)
        finally:
            shutil.rmtree(git_directory, ignore_errors=True)

    def _filter_review_ignored(self, roots: Sequence[Path], paths: Sequence[str]) -> List[str]:
        ignored = set()
        for root in roots:
            ignored.update(self._gitignored_paths(root, paths))
        for path in ignored:
            for root in roots:
                target = self._review_path(root, path)
                if target.is_symlink() or target.is_file():
                    target.unlink(missing_ok=True)
                elif target.is_dir():
                    shutil.rmtree(target)
        for root in roots:
            for directory, _directories, _filenames in os.walk(root, topdown=False):
                current = Path(directory)
                if current != root:
                    try:
                        current.rmdir()
                    except OSError:
                        pass
        return sorted(ignored)

    def prepare_merge_comparison(self, use_main: Optional[bool] = None) -> MergeComparisonSession:
        record = self._merge_review_record()
        source_label = display_version(record["source_tag"])
        session = MergeComparisonSession(record["comparison_session"], source_label)
        root = self.metadata_path / "merge-review" / session.session_id
        if root.is_symlink() or root.parent.is_symlink():
            raise GitError("合并对比会话目录不可用。")
        if (root / "session.json").is_file():
            root, data = self._review_session_data(session)
            if self._review_snapshot() != data["snapshot"]:
                raise GitError(f"工作区、分支或引用已变化，不能继续本次对比；副本保存在 {root}。")
            self._validate_review_output(root, data)
            for path in data["editable"]:
                output = self._review_file_state(root / "main", path)
                if output is not None:
                    self._review_path(root / "main", path).chmod(0o644)
            return session

        incoming = self._review_git_files(record["source_oid"])
        main = self._review_git_files(record["target_oid"])
        paths = sorted(set(main) | set(incoming))
        for directory in ("branch", "main"):
            (root / directory).mkdir(parents=True, exist_ok=False)

        special = set()
        for path in paths:
            entries = [tree.get(path) for tree in (incoming, main)]
            if (any(entry and entry[0] not in ("100644", "100755") for entry in entries)
                    or any(other.startswith(path + "/") for other in paths)):
                special.add(path)
        special.update(path for path in paths if any(path.startswith(parent + "/") for parent in special.copy()))
        for path in paths:
            if path in incoming:
                self._write_review_entry(root / "branch", path, incoming[path])
            if path in main:
                self._write_review_entry(root / "main", path, main[path])

        ignored_paths = self._filter_review_ignored((root / "branch", root / "main"), paths)
        ignored = set(ignored_paths)
        paths = [path for path in paths if path not in ignored]
        special.difference_update(ignored)
        editable, write_modes = [], {}
        for path in paths:
            left = self._review_file_state(root / "branch", path)
            right = self._review_file_state(root / "main", path)
            if (path not in special and path not in WORKSPACE_GENERATED_FILES
                    and not self._review_same_content(left, right)):
                editable.append(path)
                entry = main.get(path) or incoming.get(path)
                write_modes[path] = 0o755 if entry[0] == "100755" else 0o644

        for path in editable:
            self._review_path(root / "main", path).parent.mkdir(parents=True, exist_ok=True)
        for side in ("branch", "main"):
            for path, info in self._review_tree_state(root / side).items():
                if info["kind"] == "file":
                    self._review_path(root / side, path).chmod(
                        0o644 if side == "main" and path in editable else 0o444
                    )
            if side == "branch":
                for directory, _directories, _filenames in os.walk(root / side, topdown=False):
                    Path(directory).chmod(0o555)
        snapshot = self._review_snapshot()
        data = {
            "id": session.session_id, "source_label": source_label, "paths": paths,
            "ignored_paths": ignored_paths, "editable": editable, "write_modes": write_modes,
            "snapshot": snapshot, "left": self._review_tree_state(root / "branch"),
            "right": self._review_tree_state(root / "main"),
        }
        self._write_review_json(root / "session.json", data)
        if self._review_snapshot() != snapshot:
            raise GitError(f"准备对比时工作区或引用已变化；副本保存在 {root}。")
        return session

    def _write_review_entry(self, root: Path, path: str, entry: Tuple[str, bytes]) -> None:
        mode, contents = entry
        destination = self._review_path(root, path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            contents = b"[read-only symbolic link] " + contents + b"\n"
        elif mode == "160000":
            contents = b"[read-only Git submodule] " + contents + b"\n"
        destination.write_bytes(contents)

    def _validate_review_output(self, root: Path, data: dict) -> Tuple[dict, dict]:
        left = self._review_tree_state(root / "branch")
        right = self._review_tree_state(root / "main")
        if left != data["left"]:
            raise GitError(f"只读的分支副本已被修改，已停止写回；请恢复副本：{root / 'branch'}")
        editable = set(data["editable"])
        for path in sorted(set(data["right"]) | set(right)):
            before, after = data["right"].get(path), right.get(path)
            if path not in editable:
                if before != after:
                    if path in data.get("ignored_paths", []):
                        raise GitError(f"此路径匹配 .gitignore，不能写回：{path}。编辑副本已保留，实际 main 未写回。")
                    raise GitError(f"相同文件、VERSION、特殊文件或未知路径不可修改：{path}。编辑副本已保留，实际 main 未写回。")
            elif after and after["kind"] != "file":
                raise GitError(f"差异文件不能改为符号链接、目录或特殊文件：{path}。")
        return left, right

    def launch_merge_comparison(self, session: MergeComparisonSession) -> MergeComparisonResult:
        record = self._merge_review_record()
        root, data = self._review_session_data(session)
        if self._review_snapshot() != data["snapshot"]:
            raise GitError(f"工作区或引用已变化，不能启动对比；副本保存在 {root}。")
        self._validate_review_output(root, data)
        tool = self.compare_tool()
        label, command = COMPARE_TOOLS[tool]
        record["tool_closed"] = False
        record.pop("output_signature", None)
        self._write_review_json(self.metadata_path / "merge.json", record)
        try:
            if not shutil.which(command):
                raise GitError(f"没有找到 {label}，请安装或在设置中更换工具。")
            environment = os.environ.copy()
            # Ignored paths have already been removed from both isolated trees,
            # so every tool receives exactly the same Git-filtered inputs.
            if tool == "bcompare":
                environment["XDG_CONFIG_HOME"] = str(prepare_bcompare_config(root, merge_review=True))
                args = [command, "-solo", "-leftreadonly", f"-lefttitle={session.source_label}（只读）",
                        "-righttitle=main（编辑副本）", str(root / "branch"), str(root / "main")]
            elif tool == "meld":
                args = [command, "--label", session.source_label + "（只读）",
                        "--label", "main（编辑副本）", str(root / "branch"), str(root / "main")]
            else:
                args = [command, str(root / "branch"), str(root / "main"),
                        "--L1", session.source_label + "（只读）", "--L2", "main（编辑副本）"]
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
            if result.returncode not in (0, 1):
                raise GitError(result.stderr.strip() or f"{label} 已取消或执行失败。")
            comparison = self.merge_comparison_result(session)
            record["output_signature"] = comparison.output_signature
            record.pop("tool_error", None)
            return comparison
        except (OSError, GitError) as error:
            record["tool_error"] = str(error)
            raise GitError(f"对比未完成，实际工作区未写回；副本保存在 {root}。\n{error}") from error
        finally:
            record["tool_closed"] = True
            self._write_review_json(self.metadata_path / "merge.json", record)

    def merge_comparison_result(self, session: MergeComparisonSession) -> MergeComparisonResult:
        record = self._merge_review_record()
        if session.session_id != record["comparison_session"]:
            raise GitError("对比会话与本次手动合并不匹配。")
        root, data = self._review_session_data(session)
        if self._review_snapshot() != data["snapshot"]:
            raise GitError(f"工作区、暂存区或引用已变化，未写回；编辑副本：{root / 'main'}")
        left, right = self._validate_review_output(root, data)
        changes = []
        for path in data["editable"]:
            original = data["right"].get(path)
            output = right.get(path)
            if not self._review_same_content(original, output):
                changes.append((path, "删除" if output is None else "新增" if original is None else "更新"))
        signature = hashlib.sha256(json.dumps(
            [data, left, right], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return MergeComparisonResult(session, tuple(changes), signature)

    @staticmethod
    def _atomic_review_copy(source: Path, target: Path, mode: int) -> None:
        descriptor, name = tempfile.mkstemp(prefix=".cvm-writeback-", dir=str(target.parent))
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                source_descriptor = os.open(str(source), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(source_descriptor, "rb") as original:
                    if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
                        raise GitError("编辑副本被替换为特殊文件，已停止写回。")
                    shutil.copyfileobj(original, stream)
            temporary.chmod(mode)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def plan_branch_deletion(self, name: str) -> BranchDeletionPlan:
        self._validate_branch_name(name)
        if name == "main":
            raise GitError("main 分支不能删除。")
        self._assert_no_operation()
        self._assert_branch_not_in_other_worktree(name)
        refs = self._local_refs()
        if f"refs/heads/{name}" not in refs:
            raise GitError("本地分支不存在，请刷新分支列表。")
        if self.current_branch() == name:
            if "refs/heads/main" not in refs:
                raise GitError("缺少 main，不能删除当前分支；请先建立 main。")
            self._assert_branch_not_in_other_worktree("main")
            self._assert_clean(refs["refs/heads/main"])
        return BranchDeletionPlan(name, tuple(sorted(refs.items())))

    def plan_remote_branch_deletion(self, name: str) -> RemoteBranchDeletionPlan:
        self._validate_branch_name(name)
        self._assert_no_operation()
        if name == "main":
            raise GitError("main 分支不能删除。")
        remote_url = self._sync_target()
        refs = self._remote_refs(remote_url)
        if f"refs/heads/{name}" not in refs:
            raise GitError(f"origin/{name} 已不存在，请刷新分支列表。")
        selected = {ref: oid for ref, oid in refs.items()
                    if ref == f"refs/heads/{name}" or self._owned_ref(ref, name)
                    or self._owned_remark_ref(ref, name)}
        return RemoteBranchDeletionPlan(remote_url, name, tuple(sorted(selected.items())))

    def preview_branch_deletion(self, name: str) -> BranchDeletionPreview:
        self._validate_branch_name(name)
        if name == "main":
            raise GitError("main 分支不能删除。")
        local = self.plan_branch_deletion(name) if f"refs/heads/{name}" in self._local_refs() else None
        try:
            remote = self.plan_remote_branch_deletion(name)
            return BranchDeletionPreview(name, local, remote)
        except GitError as error:
            if local is None:
                raise
            return BranchDeletionPreview(name, local, None, str(error))

    def delete_remote_branch(self, name: str, expected: RemoteBranchDeletionPlan) -> str:
        plan = self.plan_remote_branch_deletion(name)
        if plan != expected:
            raise GitError("远程分支或 beta 标签已变化，请刷新后重新确认删除。")
        namespace = self._recovery_namespace("delete-remote-branch")
        snapshot = RemoteSyncSnapshot(plan.remote_url, f"refs/heads/{name}", ())
        selected = dict(plan.refs)
        fetched = self._fetch_remote_refs(snapshot, selected, namespace + "/incoming")
        self._save_recovery_refs(namespace, fetched, "before")
        self._save_metadata_recovery(namespace)
        if self.plan_remote_branch_deletion(name) != plan:
            raise GitError("远程分支或 beta 标签已变化，已停止删除；请刷新后重新确认。")
        self._run_remote(self._push_ref_differences(snapshot, selected), plan.remote_url)
        remaining = self._sync_refs(snapshot, self._remote_refs(plan.remote_url))
        if remaining:
            raise GitError(f"远程删除请求已执行，但该分支或 beta 又发生变化；请刷新核对。恢复点：{namespace}/before。")
        with self._after_ref_change("远程分支删除", {ref: f"已删除（原 OID：{oid}）" for ref, oid in selected.items()}, namespace + "/before"):
            self.run(["update-ref", "-d", f"refs/remotes/origin/{name}"], check=False)
            self._delete_fetched_refs(snapshot, selected, namespace + "/incoming")
        return f"已删除 origin/{name} 及其全部 beta 标签。远程旧引用恢复点：{namespace}/before。"

    def delete_branch_with_remote(
        self, name: str, expected: BranchDeletionPlan, remote: RemoteBranchDeletionPlan,
    ) -> str:
        self._validate_generated_files()
        if self.plan_branch_deletion(name) != expected:
            raise GitError("本地分支或标签已变化，请重新确认删除。")
        timed_out = False
        try:
            message = self.delete_remote_branch(name, remote)
        except RemoteTimeoutError as error:
            timed_out = True
            message = str(error).splitlines()[0]
        try:
            local_message = self.delete_branch(name, expected=expected)
        except Exception as error:
            if timed_out:
                raise GitError(f"远程删除超时，结果待确认；本地删除也未完成：{error}\n{message}") from error
            raise GitError(f"远程 {name} 及 beta 标签已删除，但本地删除未完成：{error}\n{message}") from error
        if timed_out:
            return (
                f"本地已删除，远程删除结果待确认：{name} 及其 beta 标签。\n{local_message}\n{message}\n"
                f"恢复连接后刷新或重新打开软件；若仍有 {name}（origin），可在“删除分支”中再次选择它删除远程。"
                "远程可能已成功删除，刷新后条目也可能不再出现。"
            )
        return message + "\n" + local_message

    def _remove_branch_metadata(self, name: str, deleted: Dict[str, str]) -> None:
        self.run(["config", "--local", "--remove-section", f"branch.{name}"], check=False)
        for ref in deleted:
            if ref.startswith("refs/tags/"):
                (self.metadata_path / MANIFEST_DIRECTORY / (ref[len("refs/tags/"):] + MANIFEST_SUFFIX)).unlink(missing_ok=True)
        self._write_changelog(None)

    def delete_branch(self, name: str, expected: Optional[BranchDeletionPlan] = None) -> str:
        self._validate_generated_files()
        plan = self.plan_branch_deletion(name)
        if expected is not None and expected != plan:
            raise GitError("删除确认后本地引用已变化，请重新查看删除清单。")
        before = dict(plan.local_refs)
        deleted = {ref: oid for ref, oid in before.items()
                   if ref == f"refs/heads/{name}" or self._owned_ref(ref, name)
                   or self._owned_remark_ref(ref, name)}
        namespace = self._recovery_namespace("delete-branch")
        self._save_recovery_refs(namespace, deleted, "before")
        self._save_metadata_recovery(namespace)
        original_branch = self.current_branch()
        switched = original_branch == name
        if switched:
            self._switch_generated(["switch", "--no-guess", "--no-overwrite-ignore", "--", "main"], "refs/heads/main")
        try:
            self._assert_no_operation()
            self._assert_branch_not_in_other_worktree(name)
            if self.current_branch() == name:
                raise GitError("删除前当前分支发生变化，请重新确认。")
            self._replace_managed_refs(before, {ref: oid for ref, oid in before.items() if ref not in deleted})
        except GitError:
            if switched and self.current_branch() == "main":
                self.run(["switch", "--no-guess", "--no-overwrite-ignore", "--", name], check=False)
            raise
        with self._after_ref_change("本地分支删除", {ref: f"已删除（原 OID：{oid}）" for ref, oid in deleted.items()}, namespace + "/before"):
            self._remove_branch_metadata(name, deleted)
            self.remember_working_branch()
            self.refresh_workspace_generated_files()
        return f"已删除本地分支 {name} 及其全部 beta 标签。远程分支需单独确认删除。恢复点：{namespace}。"

    def delete_merged_branch(self, name: str, expected: Optional[BranchDeletionPlan] = None) -> str:
        return self.delete_branch(name, expected=expected)

    def head_label(self) -> str:
        exact = self.run(["describe", "--tags", "--exact-match", "HEAD"], check=False).strip()
        return exact or self.run(["rev-parse", "--short", "HEAD"]).strip()

    def status(self) -> List[Change]:
        raw = self._user_status("normal")
        fields = raw.split("\0")
        changes: List[Change] = []
        index = 0
        while index < len(fields):
            field = fields[index]
            index += 1
            if not field:
                continue
            status = field[:2]
            path = field[3:]
            if "R" in status or "C" in status:
                if index < len(fields) and fields[index]:
                    path = f"{fields[index]} -> {path}"
                    index += 1
            changes.append(Change(status=status.strip() or "M", path=path))
        return changes

    def changed_files(self) -> List[str]:
        return [
            path
            for path in self.changed_paths()
            if (self.path / path).is_file() or (self.path / path).is_symlink()
        ]

    def deleted_files(self) -> List[str]:
        raw = self.run(["ls-files", "--deleted", "-z"])
        raw += self.run([
            "diff", "--cached", "--name-only", "--diff-filter=D", "--no-renames", "-z",
        ])
        return sorted({
            path for path in raw.split("\0")
            if path and path not in WORKSPACE_GENERATED_FILES and not os.path.lexists(self.path / path)
        })

    def changed_paths(self) -> List[str]:
        raw = self._user_status()
        fields = raw.split("\0")
        paths: List[str] = []
        index = 0
        while index < len(fields):
            field = fields[index]
            index += 1
            if not field:
                continue
            status = field[:2]
            path = field[3:]
            if "R" in status or "C" in status:
                if index < len(fields) and fields[index]:
                    index += 1
            paths.append(path)
        return sorted(set(paths))

    def storage_size(self) -> int:
        git_directory = self.run(["rev-parse", "--absolute-git-dir"]).strip()
        common = self.run(["rev-parse", "--git-common-dir"]).strip()
        roots = [Path(git_directory)] if git_directory else []
        if common:
            roots.append((self.path / common).resolve())
        seen = set()
        return sum(allocated_disk_usage(root, seen) for root in roots)

    def candidate_files(self) -> List[str]:
        raw = self.run(["ls-files", "-co", "--exclude-standard", "-z"])
        paths = []
        for path in raw.split("\0"):
            if not path:
                continue
            absolute = self.path / path
            if absolute.is_file() or absolute.is_symlink():
                paths.append(path)
        return self.filter_ignored(sorted(set(paths)))

    def tags(self) -> List[str]:
        output = self.run(["tag", "--sort=version:refname"])
        return [line for line in output.splitlines() if line]

    def version_tags(self, all_versions: bool = False) -> List[VersionTagInfo]:
        branch = self.current_branch()
        head = self.run(["rev-parse", "--verify", "HEAD^{commit}"], check=False).strip()
        if not all_versions and branch and branch != "main" and self.run(["rev-parse", "--is-shallow-repository"]).strip() == "true":
            raise GitError("当前为浅克隆，无法判断正式标签是否属于当前分支；请先获取完整历史，或改看“全部分支版本”。")
        tags = []
        for ref, oid in self._local_refs().items():
            if not ref.startswith("refs/tags/"):
                continue
            owner, version = parse_version_tag(ref)
            commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"]).strip()
            baseline = owner is None and branch != "main"
            visible = (branch == "main" and owner is None) or (branch is not None and owner == branch)
            if not visible and baseline and head:
                visible = self._contains_commit(commit, head)
            if branch is None:
                visible = bool(head) and self._contains_commit(commit, head)
            if all_versions or visible:
                tags.append(VersionTagInfo(
                    ref, owner, "release" if owner is None else "prerelease", version, commit, oid,
                    owner is None and branch != "main" or owner is not None and owner != branch,
                ))
        return sorted(tags, key=lambda tag: version_sort_key(tag.name), reverse=True)

    def current_version_tag(self) -> Optional[str]:
        """Find the current branch's last published tag along its first-parent history."""
        head = self.run(["rev-parse", "--verify", "HEAD^{commit}"], check=False).strip()
        if not head:
            return None
        branch = self.current_branch()
        tags = self.version_tags(all_versions=True)
        exact = [tag for tag in tags if tag.commit == head and (
            branch is None or tag.owner is None or (branch != "main" and tag.owner == branch)
        )]
        if exact:
            return max(exact, key=lambda tag: (tag.owner == branch, version_sort_key(tag.name))).name
        owned = [tag for tag in tags if branch is None or tag.owner == (None if branch == "main" else branch)]
        by_commit: Dict[str, List[str]] = {}
        for tag in owned:
            by_commit.setdefault(tag.commit, []).append(tag.name)
        for commit in self.run(["rev-list", "--first-parent", head]).splitlines():
            if commit in by_commit:
                return max(by_commit[commit], key=version_sort_key)
        if branch and branch != "main" and tags:
            return self.branch_base(branch)
        return None

    def _remark_contents(self, oid: str) -> Dict[str, str]:
        """Read the dedicated notes tree, including Git's optional fanout folders."""
        contents = {}
        for entry in self.run_bytes(["ls-tree", "-r", "-z", oid]).split(b"\0"):
            if not entry:
                continue
            try:
                header, path = entry.split(b"\t", 1)
                mode, kind, blob = header.decode("ascii").split()
                key = path.decode("ascii").replace("/", "")
                if mode != "100644" or kind != "blob" or not re.fullmatch(r"[0-9a-f]{%d}" % len(oid), key):
                    raise ValueError("invalid notes tree")
                text = self.run_bytes(["cat-file", "blob", blob]).decode("utf-8")
                if "\0" in text or key in contents:
                    raise ValueError("invalid note")
                contents[key] = text
            except (ValueError, UnicodeError) as error:
                raise GitError("版本备注格式无效，已停止操作。") from error
        return contents

    def version_remark(self, version: str) -> str:
        version = canonical_version(version)
        if not parse_version_tag(version):
            raise GitError("版本标签无效。")
        refs = self._local_refs()
        tag = refs.get("refs/tags/" + version)
        if not tag:
            raise GitError(f"版本 {display_version(version)} 不存在。")
        commit = self.run(["rev-parse", "--verify", f"{tag}^{{commit}}"]).strip()
        oid = refs.get(REMARK_REF_PREFIX + version)
        return self._remark_contents(oid).get(commit, "") if oid else ""

    def preview_version_remark(self, version: str) -> VersionRemarkSnapshot:
        self._assert_no_operation()
        version = canonical_version(version)
        if not parse_version_tag(version):
            raise GitError("版本标签无效。")
        branch = self.current_branch()
        if not branch or not self._owned_ref("refs/tags/" + version, branch):
            raise GitError("此版本的备注只读，请切换到版本所属分支后编辑。")
        refs = self._local_refs()
        tag = refs.get("refs/tags/" + version)
        if not tag:
            raise GitError(f"版本 {display_version(version)} 不存在。")
        commit = self.run(["rev-parse", "--verify", f"{tag}^{{commit}}"]).strip()
        oid = refs.get(REMARK_REF_PREFIX + version)
        text = self._remark_contents(oid).get(commit, "") if oid else ""
        return VersionRemarkSnapshot(self.path, version, branch, tag, commit, oid, text)

    def update_version_remark(
        self, version: str, text: str, *, expected: Optional[VersionRemarkSnapshot] = None,
    ) -> None:
        snapshot = self.preview_version_remark(version)
        if expected is not None and snapshot != expected:
            raise GitError("分支、版本标签或备注已变化，请重新打开备注编辑框。")
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if "\0" in text:
            raise GitError("备注不能包含空字符。")
        new_oid = None
        if text:
            # A native notes tree with one entry. Fixed metadata makes equal
            # text for the same version/commit produce the same reference OID.
            blob = self.run_bytes(["hash-object", "-w", "--stdin"], input=text.encode("utf-8")).decode().strip()
            tree = self.run(["mktree"], input=f"100644 blob {blob}\t{snapshot.commit_oid}\n").strip()
            environment = dict(os.environ, GIT_AUTHOR_NAME="Code Version Manager",
                               GIT_AUTHOR_EMAIL="code-version-manager@local",
                               GIT_COMMITTER_NAME="Code Version Manager",
                               GIT_COMMITTER_EMAIL="code-version-manager@local",
                               GIT_AUTHOR_DATE="2000-01-01T00:00:00+0000",
                               GIT_COMMITTER_DATE="2000-01-01T00:00:00+0000")
            new_oid = self.run(["-c", "commit.gpgsign=false", "commit-tree", tree,
                                "-m", "Version remark: " + snapshot.version], env=environment).strip()
        # Serialize branch switches while checking ownership and publishing the
        # independent note; the real HEAD and index are never rewritten.
        lock = self._git_path("HEAD.lock")
        try:
            descriptor = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as error:
            raise GitError(f"无法锁定当前分支，请稍后重试：{error}") from error
        try:
            os.close(descriptor)
            if self.preview_version_remark(snapshot.version) != snapshot:
                raise GitError("分支、版本标签或备注已变化，请重新打开备注编辑框。")
            ref = REMARK_REF_PREFIX + snapshot.version
            commands = ["option no-deref", f"verify refs/tags/{snapshot.version} {snapshot.tag_oid}"]
            if new_oid is not None:
                commands.append(f"update {ref} {new_oid} {snapshot.remark_oid or '0' * len(new_oid)}")
            elif snapshot.remark_oid is not None:
                commands.append(f"delete {ref} {snapshot.remark_oid}")
            else:
                commands.append(f"verify {ref} {'0' * len(snapshot.tag_oid)}")
            self.run(["update-ref", "--stdin"], input="\n".join(commands) + "\n")
        finally:
            lock.unlink()

    def _assert_version_editable(self, version: str) -> str:
        self._assert_no_operation()
        version = canonical_version(version)
        parsed = parse_version_tag(version)
        if not parsed or version not in self.tags():
            raise GitError(f"版本 {version} 不存在。")
        branch = self.current_branch()
        owner = parsed[0]
        if not branch or (owner is None and branch != "main") or (owner is not None and owner != branch):
            raise GitError("此版本属于其他分支或是继承的正式版本（只读），请切换到所属分支操作。")
        if owner is None:
            local = self._local_refs()
            remote = {}
            remote_url = self._sync_target() if self.remote_url() else ""
            self._ensure_full_history()
            if remote_url:
                remote = self._remote_refs(remote_url)
                self._ensure_objects(remote_url, remote)
            shared = self._shared_release_branches(local[f"refs/tags/{version}"], local, remote)
            if shared:
                raise GitError("其他活动分支也包含此正式标签，不能改写或删除：" + "、".join(shared))
        return version

    def version_message(self, version: str) -> str:
        version = canonical_version(version)
        if not parse_version_tag(version) or version not in self.tags():
            raise GitError(f"版本 {version} 不存在。")
        return self._version_message_unchecked(version)

    def _version_message_unchecked(self, version: str, *, oid: Optional[str] = None) -> str:
        if oid is not None:
            # Both annotated tags and lightweight-tag commits store the message
            # after the object's headers; the OID keeps concurrent edits out.
            message = self.run(["cat-file", "-p", oid]).partition("\n\n")[2].strip()
        else:
            message = self.run(
                ["for-each-ref", "--format=%(contents)", f"refs/tags/{version}"]
            ).strip()
        return "\n".join(normalize_changes(message))

    def _tags_by_commit(self) -> Dict[str, List[str]]:
        mapping: Dict[str, List[str]] = {}
        for tag in self.tags():
            commit = self.run(["rev-list", "-n", "1", tag]).strip()
            mapping.setdefault(commit, []).append(tag)
        return mapping

    def history(self, limit: int = 500, all_versions: bool = False) -> List[HistoryEntry]:
        entries: List[HistoryEntry] = []
        refs = self._local_refs()
        for tag in self.version_tags(all_versions=all_versions)[:limit]:
            commit, short_commit, day, subject = self.run([
                "show", "--no-patch", "--date=short", "--format=%H%x1f%h%x1f%ad%x1f%s", tag.commit,
            ]).strip().split("\x1f", 3)
            changes = normalize_changes(self._version_message_unchecked(tag.name))
            if changes:
                subject = changes[0]
            if tag.read_only:
                subject = ("[继承的正式版本 · 只读] " if tag.owner is None else "[其他分支 · 只读] ") + subject
            remark_oid = refs.get(REMARK_REF_PREFIX + tag.name)
            remark = self._remark_contents(remark_oid).get(commit, "") if remark_oid else ""
            entries.append(HistoryEntry(commit, short_commit, day, subject, (tag.name,), tag.read_only, remark))
        return entries

    def next_version(self) -> str:
        tags = self.tags()
        branch = self.current_branch()
        if not branch or branch == "main":
            releases = [tag for tag in tags if VERSION_PATTERN.fullmatch(tag)]
            latest = max((version_key(tag) for tag in releases), default=(0, 0, 0))
            return "v" + ".".join(str(value) for value in (*latest[:-1], latest[-1] + 1))
        base = self.branch_base(branch)
        numbers = [
            prerelease_sequence(parsed[1])
            for tag in tags for parsed in [parse_version_tag(tag)]
            if parsed and parsed[0] == branch and parsed[1].startswith(base + "-beta.")
        ]
        return version_tag_name(branch, f"{base}-beta.0.0.{max(numbers, default=0) + 1}")

    def manifest(self, reference: str) -> Optional[List[str]]:
        tag = self._tag_for_reference(reference)
        if not tag:
            return None
        manifest_path = (
            self.metadata_path
            / MANIFEST_DIRECTORY
            / f"{tag}{MANIFEST_SUFFIX}"
        )
        try:
            content = manifest_path.read_text(encoding="utf-8")
        except OSError:
            return None
        return [line for line in content.splitlines() if line and line not in WORKSPACE_GENERATED_FILES]

    def _tag_for_reference(self, reference: str) -> Optional[str]:
        reference = canonical_version(reference)
        if reference in self.tags():
            return reference
        if reference == "HEAD":
            tag = self.current_version_tag()
            if tag and self.run(["rev-parse", f"{tag}^{{commit}}"]).strip() == self.run(["rev-parse", "HEAD"]).strip():
                return tag
        tags = self.run(["tag", "--points-at", reference], check=False).splitlines()
        return sorted(tags, key=version_sort_key)[-1] if tags else None

    def default_package_files(self) -> List[str]:
        previous = self.manifest("HEAD")
        candidates = set(self.candidate_files())
        if previous is None:
            return sorted(candidates)
        return sorted((set(previous) | set(self.changed_files())) & candidates)

    def _write_manifest(self, version: str, selected_files: Sequence[str]) -> Path:
        manifest_path = (
            self.metadata_path
            / MANIFEST_DIRECTORY
            / f"{version}{MANIFEST_SUFFIX}"
        )
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text("".join(f"{path}\n" for path in sorted(selected_files)), encoding="utf-8")
        return manifest_path

    def changelog_text(self, pending=None, *, current_branch_only: bool = False) -> str:
        sections = []
        if pending:
            version, message, _file_count = pending
            sections.append((version, date.today().isoformat(), normalize_changes(message)))
        if current_branch_only:
            tags = [tag.name for tag in self.version_tags()]
        else:
            tags = [tag for tag in self.tags() if parse_version_tag(tag)]
        for tag in sorted(tags, key=version_sort_key, reverse=True):
            commit = self.run(["rev-list", "-n", "1", tag]).strip()
            version_date = self.run(
                ["show", "-s", "--date=short", "--format=%ad", commit]
            ).strip()
            message = self._version_message_unchecked(tag)
            sections.append((tag, version_date, normalize_changes(message)))
        return self._format_changelog(sections)

    def _format_changelog(self, sections: Sequence[Tuple[str, str, Sequence[str]]]) -> str:
        workspace_name = self.path.name
        title = f"Changelog for {workspace_name}"
        marker = "^" * max(39, len(title))
        lines = [marker, title, marker, ""]
        for version, version_date, changes in sections:
            label = version[1:] if version.startswith("v") else display_version(version)
            heading = f"{label} ({version_date})"
            lines.extend(
                [
                    heading,
                    "-" * len(heading),
                    *[f"* {change}" for change in changes],
                    "",
                ]
            )
        if not sections:
            lines.extend(["尚无版本", "--------", ""])
        return "\n".join(lines)

    def _version_export_contents(self, version: str, refs: Dict[str, str]) -> Dict[str, str]:
        """Build archive metadata from a tag snapshot, independently of HEAD."""
        if self.run(["rev-parse", "--is-shallow-repository"]).strip() == "true":
            raise GitError("当前为浅克隆，无法生成完整版本历史；请先获取完整历史再下载版本。")
        owner, _number = parse_version_tag(version)
        selected_key = version_sort_key(version)
        selected_oid = refs[f"refs/tags/{version}"]
        selected_commit = self.run(["rev-parse", "--verify", f"{selected_oid}^{{commit}}"]).strip()
        sections = []
        for ref in sorted(refs, key=version_sort_key, reverse=True):
            parsed = parse_version_tag(ref)
            if not parsed or parsed[0] not in (None, owner):
                continue
            tag = canonical_version(ref)
            if version_sort_key(tag) > selected_key:
                continue
            oid = refs[ref]
            commit = self.run(["rev-parse", "--verify", f"{oid}^{{commit}}"]).strip()
            if not self._contains_commit(commit, selected_commit):
                continue
            version_date = self.run(["show", "-s", "--date=short", "--format=%ad", commit]).strip()
            message = self._version_message_unchecked(tag, oid=oid)
            sections.append((tag, version_date, normalize_changes(message)))
        return {
            WORKSPACE_VERSION: workspace_version_value(version) + "\n",
            WORKSPACE_CHANGELOG: self._format_changelog(sections),
        }

    def _write_changelog(self, pending) -> Path:
        changelog_path = self.metadata_path / MANAGER_CHANGELOG
        changelog_path.parent.mkdir(parents=True, exist_ok=True)
        changelog_path.write_text(self.changelog_text(pending), encoding="utf-8")
        return changelog_path

    def _prepare_changelog_download(self, destination: Path, content: str) -> Path:
        self._validate_changelog_destination(destination)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=destination.parent,
                prefix=f".{destination.name}.", delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            return temporary_path
        except OSError as error:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise GitError(f"无法写入 {destination.name}：{error}") from error

    def _install_changelog_download(self, temporary_path: Path, destination: Path) -> None:
        self._validate_changelog_destination(destination)
        mode = stat.S_IMODE(destination.lstat().st_mode) if destination.exists() else 0o644
        temporary_path.chmod(mode)
        os.replace(temporary_path, destination)

    def download_changelog(self, destination: Path, all_versions: bool = False) -> None:
        temporary_path = self._prepare_changelog_download(
            destination, self.changelog_text(current_branch_only=not all_versions),
        )
        try:
            self._install_changelog_download(temporary_path, destination)
        except OSError as error:
            raise GitError(f"无法写入 {destination.name}：{error}") from error
        finally:
            temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _validate_changelog_destination(destination: Path) -> None:
        try:
            mode = destination.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise GitError(f"无法写入 {destination}：目标路径必须是普通文件。")

    def _validate_generated_files(self, target: Optional[str] = None) -> None:
        for name in WORKSPACE_GENERATED_FILES:
            self._validate_changelog_destination(self.path / name)
        if target:
            for entry in self.run(["ls-tree", "-z", target, "--", *WORKSPACE_GENERATED_FILES]).split("\0"):
                if entry and entry.split()[0] not in ("100644", "100755"):
                    name = entry.split("\t", 1)[1]
                    raise GitError(f"目标版本中的 {name} 必须是普通文件，请先处理旧版本路径。")

    def _ignore_workspace_generated_files(self) -> None:
        # Older branches may not have the migrated .gitignore yet. This local
        # fallback keeps generated untracked files out of Git without dirtying it.
        exclude = self._git_path("info/exclude")
        content = exclude.read_bytes() if exclude.exists() else b""
        updated = append_generated_ignore_rules(content)
        if updated != content:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_bytes(updated)

    def _prepare_generated_files(self, pending=None) -> Dict[str, Optional[Path]]:
        self._validate_generated_files()
        tag = pending[0] if pending else self.current_version_tag()
        contents = {
            WORKSPACE_VERSION: workspace_version_value(tag) + "\n" if tag else None,
            WORKSPACE_CHANGELOG: self.changelog_text(pending, current_branch_only=True),
        }
        prepared = {}
        try:
            for name, content in contents.items():
                prepared[name] = (self._prepare_changelog_download(self.path / name, content)
                                  if content is not None else None)
            return prepared
        except Exception:
            for temporary in prepared.values():
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            raise

    def _install_generated_files(self, prepared: Dict[str, Optional[Path]]) -> None:
        self._validate_generated_files()
        backups = {name: ((self.path / name).read_bytes(), stat.S_IMODE((self.path / name).stat().st_mode))
                   if (self.path / name).exists() else None for name in prepared}
        installed = []
        try:
            for name, temporary in prepared.items():
                if temporary is None:
                    (self.path / name).unlink(missing_ok=True)
                else:
                    self._install_changelog_download(temporary, self.path / name)
                installed.append(name)
        except Exception:
            for name in installed:
                previous = backups[name]
                if previous is None:
                    (self.path / name).unlink(missing_ok=True)
                else:
                    temporary = self._prepare_changelog_download(
                        self.path / name, "")
                    temporary.write_bytes(previous[0])
                    try:
                        temporary.chmod(previous[1])
                        os.replace(temporary, self.path / name)
                    finally:
                        temporary.unlink(missing_ok=True)
            raise

    def refresh_workspace_generated_files(self) -> None:
        prepared = self._prepare_generated_files()
        try:
            self._ignore_workspace_generated_files()
            self._install_generated_files(prepared)
        except OSError as error:
            raise GitError(f"无法刷新工作区 VERSION / CHANGELOG.rst：{error}") from error
        finally:
            for temporary in prepared.values():
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def _user_status(self, untracked: str = "all") -> str:
        # Disable rename collapsing so moving a generated file to a source path
        # still reports the source addition, and vice versa.
        return self.run(["-c", "status.renames=false", "status", "--porcelain=v1", "-z",
                         "--untracked-files=" + untracked, "--", ".",
                         *[":(top,exclude,literal)" + name for name in WORKSPACE_GENERATED_FILES]])

    @contextmanager
    def _generated_file_transition(self, target: str):
        """Allow safe checkout of legacy trees that still track generated files."""
        self._validate_generated_files(target)
        original = {name: ((self.path / name).read_bytes(), stat.S_IMODE((self.path / name).stat().st_mode))
                    if (self.path / name).exists() else None for name in WORKSPACE_GENERATED_FILES}
        index = self._git_path("index")
        checkpoint = {"index": index.read_bytes() if index.exists() else None}
        try:
            head = self.run(["rev-parse", "--verify", "HEAD"], check=False).strip()
            if head:
                self.run(["reset", "--quiet", "HEAD", "--", *WORKSPACE_GENERATED_FILES])
            else:
                self.run(["update-index", "--force-remove", "--", *WORKSPACE_GENERATED_FILES])
            for name in WORKSPACE_GENERATED_FILES:
                tracked = self.run(["ls-files", "--", name]).strip()
                if tracked:
                    self.run(["checkout-index", "--force", "--", name])
                else:
                    (self.path / name).unlink(missing_ok=True)
            yield checkpoint
        except Exception:
            if checkpoint["index"] is None:
                index.unlink(missing_ok=True)
            else:
                index.write_bytes(checkpoint["index"])
            for name, previous in original.items():
                if previous is None:
                    (self.path / name).unlink(missing_ok=True)
                else:
                    temporary = self._prepare_changelog_download(self.path / name, "")
                    try:
                        temporary.write_bytes(previous[0])
                        temporary.chmod(previous[1])
                        os.replace(temporary, self.path / name)
                    finally:
                        temporary.unlink(missing_ok=True)
            raise

    def _switch_generated(self, arguments: Sequence[str], target: str) -> None:
        with self._generated_file_transition(target):
            self.run(arguments)

    def _add_paths(
        self, paths: Sequence[str], *, env: Optional[Dict[str, str]] = None,
    ) -> None:
        for start in range(0, len(paths), 200):
            self.run(
                ["--literal-pathspecs", "add", "--", *paths[start : start + 200]],
                env=env,
            )

    def filter_ignored(self, paths: Sequence[str]) -> List[str]:
        if not paths:
            return []
        payload = "\0".join(paths) + "\0"
        result = subprocess.run(
            ["git", "-C", str(self.path), "check-ignore", "--no-index", "--verbose", "--stdin", "-z"],
            input=payload.encode("utf-8", "surrogateescape"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode not in (0, 1):
            message = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitError(message or "无法读取工作空间的 Git 忽略规则。")
        ignored = ignored_paths_from_git(result.stdout)
        return [path for path in paths if path not in ignored and path not in WORKSPACE_GENERATED_FILES]

    def ignored_tracked_files(self) -> List[str]:
        # Include HEAD as well as the index so staged removals are not missed.
        raw = self.run(["ls-files", "--cached", "-z"])
        if self.run(["rev-parse", "--verify", "HEAD"], check=False).strip():
            raw += self.run(["ls-tree", "-r", "--name-only", "-z", "HEAD"])
        tracked = sorted({path for path in raw.split("\0") if path})
        return sorted(set(tracked) - set(self.filter_ignored(tracked)))

    def save_version(
        self,
        version: str,
        message: str,
        selected_files: Sequence[str],
        selected_scopes: Optional[Sequence[str]] = None,
    ) -> None:
        self._assert_no_operation()
        self._validate_generated_files()
        if self.current_branch() is None:
            raise GitError("当前正在查看历史版本。请先返回工作分支，再发布新版本。")
        branch = self.current_branch()
        version = canonical_version(version, branch)
        parsed = parse_version_tag(version)
        if not parsed or (branch == "main" and parsed[0] is not None) or (branch != "main" and parsed[0] != branch):
            raise GitError("main 只能发布正式版本；开发分支只能发布自己的预发布版本，如 test1/v0.3.0-beta.0.0.1。")
        if branch != "main" and not is_new_prerelease(parsed[1]):
            raise GitError("新预发布版本必须使用 beta.0.0.序号 格式，例如 v0.3.0-beta.0.0.1；旧 beta 标签仍可查看。")
        if branch != "main" and not any(VERSION_PATTERN.fullmatch(tag) for tag in self.tags()):
            raise GitError("尚无正式版本，请先在 main 发布首个正式版本，再创建开发预发布版本。")
        if branch != "main":
            base = self.branch_base(branch)
            if parsed[1].split("-beta.", 1)[0] != base:
                raise GitError(f"此分支基线固定为 {base}，请使用 {display_version(self.next_version())}。")
        if version in self.tags():
            raise GitError(f"版本 {version} 已存在。")
        ensure_git_identity(self)
        changes = normalize_changes(message)
        if not changes:
            raise GitError("至少填写一条改动内容。")
        commit_message = changes[0]
        if len(changes) > 1:
            commit_message += "\n\n" + "\n".join(changes[1:])
        # Prepare both outputs before touching the release tree or user index.
        prepared = self._prepare_generated_files((version, message, 0))
        gitignore = self.path / ".gitignore"
        previous_ignore = gitignore.read_bytes() if gitignore.is_file() and not gitignore.is_symlink() else None
        had_changelog = (self.path / WORKSPACE_CHANGELOG).exists()
        committed = False
        created_commit = ""
        version_created = False
        try:
            added = prepare_workspace_release_files(self.path)
            selected = validate_selected_files(self.path, sorted(set(selected_files) | set(added)))
            selected = self.filter_ignored(selected)
            # Required migration rules must be recorded even if the user did not
            # select dotfiles, or has a broad ignore rule matching .gitignore.
            old_ignore_oid = self.run(["rev-parse", "--verify", "--quiet", "HEAD:.gitignore"], check=False).strip()
            old_ignore = self.run_bytes(["cat-file", "blob", old_ignore_oid]) if old_ignore_oid else b""
            if added or append_generated_ignore_rules(old_ignore) != old_ignore:
                selected = sorted(set(selected) | {".gitignore"})
            scopes = validate_top_level_scopes(selected_scopes or [])
            deleted = self.filter_ignored([
                path for path in self.deleted_files()
                if any(path == scope or path.startswith(scope + "/") for scope in scopes)
            ])
            tracked_ignored = set(self.ignored_tracked_files())
            ignored_removals = sorted((tracked_ignored | set(WORKSPACE_GENERATED_FILES))
                                      - ({".gitignore"} if ".gitignore" in selected else set()))
            if not selected and not deleted and not tracked_ignored:
                raise GitError("至少选择一个未被 .gitignore 排除的文件或已删除项。")
            if self.run(["ls-files", "--unmerged", "-z"]):
                raise GitError("Git 工作区存在尚未解决的合并冲突。请先解决冲突再发布版本。")
            self.metadata_path.mkdir(parents=True, exist_ok=True)
            added_paths = sorted(set(selected) | set(deleted))
            paths = sorted(set(added_paths) | set(ignored_removals))
            with tempfile.TemporaryDirectory(prefix="publish-", dir=self.metadata_path) as temporary:
                environment = os.environ.copy()
                environment["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
                has_head = self.run(["rev-parse", "--verify", "HEAD"], check=False).strip()
                self.run(["read-tree", "HEAD"] if has_head else ["read-tree", "--empty"], env=environment)
                self._add_paths([path for path in added_paths if path != ".gitignore"], env=environment)
                if ".gitignore" in selected:
                    self.run(["add", "--force", "--", ".gitignore"], env=environment)
                self.run(["update-index", "--force-remove", "-z", "--stdin"],
                         input="\0".join(ignored_removals) + "\0", env=environment)
                self.run(["commit", "--allow-empty", "-m", commit_message], env=environment)
                committed = True
                created_commit = self.run(["rev-parse", "HEAD"]).strip()
                self.run(["--literal-pathspecs", "reset", "--quiet", "HEAD",
                          "--pathspec-from-file=-", "--pathspec-file-nul"], input="\0".join(paths) + "\0")
            self.run(["tag", "-a", version, "-m", commit_message])
            version_created = True
            self._write_manifest(version, selected)
            self._write_changelog(None)
            try:
                # Rebuild from actual tags after the annotated tag is created.
                notes = prepared[WORKSPACE_CHANGELOG]
                with notes.open("w", encoding="utf-8") as handle:
                    handle.write(self.changelog_text(current_branch_only=True))
                    handle.flush()
                    os.fsync(handle.fileno())
                self._ignore_workspace_generated_files()
                self._install_generated_files(prepared)
            except (GitError, OSError) as error:
                raise GitError(
                    f"版本 {display_version(version)} 已发布到本地，但自动下载 VERSION / CHANGELOG.rst 失败：{error}。"
                    "请修复文件问题后重新切换当前分支重试，无需重复发布。"
                ) from error
        except Exception as error:
            if not committed:
                if previous_ignore is None:
                    if gitignore.is_file() and not gitignore.is_symlink():
                        gitignore.unlink()
                else:
                    gitignore.write_bytes(previous_ignore)
                if not had_changelog:
                    (self.path / WORKSPACE_CHANGELOG).unlink(missing_ok=True)
            if committed:
                stage = f"版本 {display_version(version)} 已发布到本地" if version_created else "代码提交已完成，但版本标签尚未创建"
                raise GitError(f"{stage}，后续处理失败：{error}\n提交 OID：{created_commit or '请检查 HEAD'}；"
                               f"分支：{branch}；版本标签：{version}。\n"
                               "本次发布没有独立恢复点；请按提交 OID 核对并修复，无需重复提交。") from error
            raise
        finally:
            for temporary in prepared.values():
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def update_version_message(self, version: str, message: str) -> None:
        self._validate_generated_files()
        version = self._assert_version_editable(version)
        changes = normalize_changes(message)
        if not changes:
            raise GitError("至少填写一条改动内容。")
        commit_message = changes[0]
        if len(changes) > 1:
            commit_message += "\n\n" + "\n".join(changes[1:])
        commit = self.run(["rev-list", "-n", "1", version]).strip()
        ensure_git_identity(self)
        old_oid = self.run(["rev-parse", "refs/tags/" + version]).strip()
        namespace = self._recovery_namespace("update-version-message")
        self._save_recovery_refs(namespace, {"refs/tags/" + version: old_oid}, "before")
        backup = self._save_metadata_recovery(namespace)
        self.run(["tag", "-f", "-a", version, "-m", commit_message, commit])
        new_oid = self.run(["rev-parse", "refs/tags/" + version]).strip()
        with self._after_ref_change("版本说明修改", {"refs/tags/" + version: new_oid}, f"{namespace}/before；{backup}"):
            (self.metadata_path / MANIFEST_DIRECTORY / (version + MANIFEST_SUFFIX)).unlink(missing_ok=True)
            self._write_changelog(None)
            self.refresh_workspace_generated_files()

    def switch_main(self) -> None:
        self.switch_branch("main")

    def preview_version_deletion(self, version: str) -> VersionDeletionPlan:
        """Check tag ownership and explain whether its tip commit can be removed."""
        self._validate_generated_files()
        version = self._assert_version_editable(version)
        branch = self.current_branch()
        if not branch:
            raise GitError("当前正在查看历史版本，请返回工作分支后重新确认删除。")
        tag_oid = self.run(["rev-parse", "--verify", f"refs/tags/{version}"]).strip()
        head = self.run(["rev-parse", "--verify", "HEAD^{commit}"]).strip()
        remark_oid = self._local_refs().get(REMARK_REF_PREFIX + version)
        plan = VersionDeletionPlan(version, branch, tag_oid, head, remark_oid=remark_oid)
        try:
            self._ensure_full_history()
            self._assert_branch_not_in_other_worktree(branch)
            if self.run(["ls-files", "--unmerged", "-z"]):
                raise GitError("暂存区存在尚未解决的冲突，不能删除版本提交。")
            commit = self.run(["rev-parse", "--verify", f"{tag_oid}^{{commit}}"]).strip()
            if commit != head:
                raise GitError(f"所选版本不是 {branch} 的末尾提交；不能删除历史中间提交。")
            if self.run(["tag", "--points-at", head]).splitlines() != [version]:
                raise GitError("该提交还有其他标签，不能直接删除。")
            parents = self.run(["rev-list", "--parents", "-n", "1", head]).split()[1:]
            if not parents:
                raise GitError("首个 Git 提交不能用此方式删除。")
            if len(parents) != 1:
                raise GitError("该提交有多个父提交，不能用此方式删除。")
            parent = parents[0]
            self._validate_generated_files(parent)
            if branch != "main":
                base = self.branch_base(branch)
                base_oid = self.run(["rev-parse", "--verify", f"refs/tags/{base}"]).strip()
                base_commit = self.run(["rev-parse", "--verify", f"{base_oid}^{{commit}}"]).strip()
                if not self._contains_commit(base_commit, parent):
                    raise GitError("回退目标不包含分支的固定正式基线，不能删除该提交。")
                plan = replace(plan, base_version=base, base_oid=base_oid)
            return replace(plan, parent_oid=parent)
        except GitError as error:
            return replace(plan, commit_error=str(error))

    def delete_version(
        self, version: str, expected: Optional[VersionDeletionPlan] = None,
    ) -> None:
        self._validate_generated_files()
        version = self._assert_version_editable(version)
        if expected is not None and self.preview_version_deletion(version) != expected:
            raise GitError("删除确认后分支或版本标签已变化，请重新确认。")
        tag_oid = expected.tag_oid if expected is not None else self.run([
            "rev-parse", "--verify", f"refs/tags/{version}",
        ]).strip()
        remark_ref = REMARK_REF_PREFIX + version
        remark_oid = expected.remark_oid if expected is not None else self._local_refs().get(remark_ref)
        commands = ["option no-deref", f"delete refs/tags/{version} {tag_oid}"]
        commands.append(f"delete {remark_ref} {remark_oid}" if remark_oid else
                        f"verify {remark_ref} {'0' * len(tag_oid)}")
        namespace = self._recovery_namespace("delete-version")
        old_refs = {"refs/tags/" + version: tag_oid}
        if remark_oid:
            old_refs[remark_ref] = remark_oid
        self._save_recovery_refs(namespace, old_refs, "before")
        backup = self._save_metadata_recovery(namespace)
        self.run(["update-ref", "--stdin"], input="\n".join(commands) + "\n")
        with self._after_ref_change("版本删除", {ref: f"已删除（原 OID：{oid}）" for ref, oid in old_refs.items()}, f"{namespace}/before；{backup}"):
            self._remove_version_metadata(version)

    def delete_latest_version_commit(
        self, version: str, expected: Optional[VersionDeletionPlan] = None,
    ) -> str:
        plan = self.preview_version_deletion(version)
        if expected is not None and plan != expected:
            raise GitError("删除确认后分支、版本标签或正式基线已变化，请重新确认。")
        if not plan.can_delete_commit:
            raise GitError(plan.commit_error)
        before = {f"refs/heads/{plan.branch}": plan.head_oid,
                  f"refs/tags/{plan.version}": plan.tag_oid}
        after = {f"refs/heads/{plan.branch}": plan.parent_oid}
        before[REMARK_REF_PREFIX + plan.version] = plan.remark_oid
        if plan.base_version:
            # Verify the dependency in the same transaction without rewriting it.
            before[f"refs/tags/{plan.base_version}"] = plan.base_oid
            after[f"refs/tags/{plan.base_version}"] = plan.base_oid
        index = self._git_path("index")
        index_lock = index.with_name(index.name + ".lock")
        try:
            descriptor = os.open(str(index_lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as error:
            raise GitError(f"无法锁定 Git 暂存区，请检查是否有其他 Git 操作：{error}") from error
        namespace = self._recovery_namespace("delete-version-commit")
        backup = None
        applied = False
        owns_index_lock = True
        try:
            # Holding index.lock prevents Git add/switch from changing the index
            # between deciding soft/mixed semantics and publishing the result.
            with os.fdopen(descriptor, "wb") as locked:
                original_index = index.read_bytes() if index.exists() else None
                backup = self._save_metadata_recovery(namespace)
                if original_index is not None:
                    (backup / "index").write_bytes(original_index)
                (backup / "version-deletion.json").write_text(json.dumps({
                    "version": plan.version, "branch": plan.branch,
                    "tag_oid": plan.tag_oid, "head_oid": plan.head_oid,
                    "parent_oid": plan.parent_oid, "base_version": plan.base_version,
                    "remark_oid": plan.remark_oid,
                    "index_exists": original_index is not None,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                self._save_recovery_refs(namespace, before, "before")
                if self.preview_version_deletion(plan.version) != plan:
                    raise GitError("准备恢复点期间分支、标签或基线已变化，请重新确认。")
                staged = self.run(["diff", "--cached", "--name-only", "-z", plan.head_oid])
                if not staged:
                    # Prepare a replacement index independently; never check out
                    # files or run reset after the checked ref transaction.
                    with tempfile.TemporaryDirectory(prefix="delete-version-", dir=self.metadata_path) as temporary:
                        next_index = Path(temporary) / "index"
                        environment = dict(os.environ, GIT_INDEX_FILE=str(next_index))
                        self.run(["read-tree", "--reset", plan.parent_oid], env=environment)
                        locked.write(next_index.read_bytes())
                    locked.flush()
                    os.fsync(locked.fileno())
                    os.fchmod(locked.fileno(), stat.S_IMODE(index.stat().st_mode) if index.exists() else 0o644)
            self._replace_managed_refs(before, after)
            applied = True
            if not staged:
                os.replace(index_lock, index)
                owns_index_lock = False
        except (GitError, OSError) as error:
            rollback_error = ""
            if applied:
                try:
                    self._replace_managed_refs(after, before)
                except GitError as failure:
                    rollback_error = f"\n引用回滚未完成（可能有并发修改），请按恢复点核对：{failure}"
            location = f"\n引用恢复点：{namespace}/before；恢复资料：{backup}。" if backup else ""
            raise GitError(f"删除版本及提交未完成：{error}{rollback_error}{location}") from error
        finally:
            if owns_index_lock:
                index_lock.unlink(missing_ok=True)
        try:
            if plan.base_version:
                # Imported branches may not have a cache. Keep the original base
                # even when deleting their last beta, before regenerating files.
                key = f"branch.{plan.branch}.codeVersionManagerBase"
                cached = self.run(["config", "--local", "--get", key], check=False).strip()
                if cached and cached != plan.base_version:
                    raise GitError("分支基线配置已变化，请检查恢复资料。")
                if not cached:
                    self.run(["config", "--local", key, plan.base_version])
            self._remove_version_metadata(plan.version)
        except (GitError, OSError) as error:
            raise GitError(
                f"版本 {display_version(plan.version)} 及其分支末尾提交已删除，当前文件和原有暂存内容已保留；"
                f"元数据或生成文件刷新未完成：{error}\n当前分支 OID：{plan.parent_oid}\n恢复资料：{backup}；引用恢复点：{namespace}/before。"
                "请修复后重新切换当前分支刷新生成文件，无需重复删除。"
            ) from error
        return (f"版本 {display_version(plan.version)} 及其分支末尾提交已删除；{plan.branch} 已退回 {plan.parent_oid[:12]}。"
                f"当前文件和原有暂存内容已保留。恢复资料：{backup}；引用恢复点：{namespace}/before。")

    def _remove_version_metadata(self, version: str) -> None:
        manifest_path = (
            self.metadata_path
            / MANIFEST_DIRECTORY
            / f"{version}{MANIFEST_SUFFIX}"
        )
        try:
            manifest_path.unlink()
        except FileNotFoundError:
            pass
        self._write_changelog(None)
        self.refresh_workspace_generated_files()

    @contextmanager
    def _history_archive(self, reference: str):
        """Keep historical content on disk and never extract archive links."""
        with tempfile.TemporaryDirectory(prefix="cvm-history-") as temporary:
            archive = Path(temporary) / "archive.tar"
            paths = self.manifest(reference)
            if paths == []:
                with tarfile.open(archive, "w:"):
                    pass
            else:
                arguments = ["--literal-pathspecs", "archive", "--format=tar",
                             f"--output={archive}", reference]
                if paths:
                    arguments.extend(["--", *paths])
                self.run(arguments)
            with tarfile.open(archive, "r:") as bundle:
                yield bundle

    @staticmethod
    def _archive_name(name: str) -> str:
        value = name.rstrip("/")
        if (not value or value.startswith("/") or "\\" in value or "\0" in value
                or any(part in ("", ".", "..") or part.lower() == ".git"
                       for part in value.split("/"))):
            raise GitError(f"版本包包含不安全的文件路径：{name!r}")
        return value

    def materialize(self, reference: str, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            raise GitError("历史副本目录不能是符号链接。")
        seen = set()
        with self._history_archive(reference) as bundle:
            for member in bundle:
                name = self._archive_name(member.name)
                if not (member.isdir() or member.isfile() or member.issym()):
                    raise GitError(f"版本包包含硬链接或特殊成员：{member.name}")
                if name in WORKSPACE_GENERATED_FILES:
                    continue
                if name in seen:
                    raise GitError(f"版本包包含重复路径：{name}")
                seen.add(name)
                target = self._review_path(destination, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir():
                    if target.is_symlink():
                        raise GitError("历史副本包含不安全链接。")
                    target.mkdir(exist_ok=True)
                else:
                    with target.open("xb") as output:
                        if member.issym():
                            output.write(("[read-only symbolic link] " + member.linkname + "\n").encode("utf-8"))
                        else:
                            with bundle.extractfile(member) as incoming:
                                shutil.copyfileobj(incoming, output)
                    target.chmod(0o444 if member.issym() else (0o755 if member.mode & 0o111 else 0o644))

    def compare(self, left: str, right: Optional[str] = None) -> None:
        compare_tool = self.compare_tool()
        tool_label, command_name = COMPARE_TOOLS[compare_tool]
        if not shutil.which(command_name):
            raise GitError(f"没有找到 {tool_label}，请先安装或在“设置”中选择其他对比工具。")
        with tempfile.TemporaryDirectory(prefix="code-version-manager-compare-") as temporary:
            root = Path(temporary)
            left_label = display_version(canonical_version(left)) if parse_version_tag(left) else left
            left_directory = root / ("left_" + reference_folder_name(left_label, "version")[:120])
            left_title = f"{left_label}（历史版本）"
            self.materialize(left, left_directory)
            if right:
                right_label = display_version(canonical_version(right)) if parse_version_tag(right) else right
                right_directory = root / ("right_" + reference_folder_name(right_label, "version")[:120])
                right_title = f"{right_label}（历史版本）"
                self.materialize(right, right_directory)
                read_only_option = "-readonly"
            else:
                right_directory = self.path
                branch = self.current_branch()
                right_title = f"当前工作区 · {branch}" if branch else "当前工作区（游离 HEAD）"
                read_only_option = "-leftreadonly"
            environment = os.environ.copy()
            command = [command_name]
            if compare_tool == "bcompare":
                config_home = prepare_bcompare_config(root)
                environment["XDG_CONFIG_HOME"] = str(config_home)
                command.extend(["-solo", read_only_option, f"-filters={BCOMPARE_FILTER}"])
                command.extend([f"-lefttitle={left_title}", f"-righttitle={right_title}"])
            elif compare_tool == "meld":
                command.extend(["--label", left_title, "--label", right_title])
            else:
                command.extend(["--L1", left_title, "--L2", right_title])
            command.extend([str(left_directory), str(right_directory)])
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=environment,
            )
            if result.returncode not in (0, 1):
                raise GitError(result.stderr.strip() or f"{tool_label} 启动失败。")

    @staticmethod
    def _export_target_state(destination: Path):
        try:
            info = destination.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise GitError("导出目标必须是普通文件，不能是目录、链接或特殊文件。")
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)

    def export(self, reference: str, destination: Path) -> None:
        destination = Path(destination)
        before = self._export_target_state(destination)
        descriptor, name = tempfile.mkstemp(prefix=".cvm-export-", suffix=".zip", dir=str(destination.parent))
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w+b") as output:
                generated = {}
                archive_reference = reference
                version = canonical_version(reference)
                if parse_version_tag(version):
                    refs = self._local_refs()
                    tag_ref = f"refs/tags/{version}"
                    if tag_ref in refs:
                        archive_reference = refs[tag_ref]
                        generated = self._version_export_contents(version, refs)
                        reference = version
                paths = self.manifest(reference)
                with zipfile.ZipFile(output, "w") as bundle:
                    if paths != []:
                        with tempfile.TemporaryDirectory(prefix="code-version-manager-export-") as workspace:
                            original = Path(workspace) / "archive.zip"
                            args = ["--literal-pathspecs", "archive", "--format=zip", f"--output={original}", archive_reference]
                            if paths:
                                args.extend(["--", *paths])
                            self.run(args)
                            with zipfile.ZipFile(original) as source:
                                bundle.comment = source.comment
                                seen = set()
                                for member in source.infolist():
                                    relative = self._archive_name(member.filename)
                                    kind = stat.S_IFMT(member.external_attr >> 16)
                                    if kind not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                                        raise GitError("版本包包含特殊成员。")
                                    if (relative in WORKSPACE_GENERATED_FILES or
                                            generated and relative.split("/", 1)[0] in WORKSPACE_GENERATED_FILES):
                                        continue
                                    if relative in seen:
                                        raise GitError("版本包包含重复路径。")
                                    seen.add(relative)
                                    with source.open(member) as incoming, bundle.open(member, "w") as outgoing:
                                        shutil.copyfileobj(incoming, outgoing)
                    for filename, content in generated.items():
                        member = zipfile.ZipInfo(filename)
                        member.external_attr = (stat.S_IFREG | 0o644) << 16
                        bundle.writestr(member, content.encode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
            if before != self._export_target_state(destination):
                raise GitError("导出期间目标文件发生变化，未覆盖；请重新选择导出位置。")
            if before is not None:
                temporary.chmod(stat.S_IMODE(before[2]))
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def commit_details(self, reference: str) -> str:
        return self.run(["show", "--stat", "--format=fuller", reference])


def version_key(value: str):
    match = VERSION_PATTERN.match(value)
    return tuple(int(item) for item in match.group(1).split(".")) if match else (-1,)


def allocated_disk_usage(path: Path, seen: Optional[set] = None) -> int:
    total = 0
    if seen is None:
        seen = set()
    for current, directories, filenames in os.walk(path, followlinks=False):
        for candidate in [Path(current), *[Path(current) / name for name in directories + filenames]]:
            try:
                file_stat = candidate.lstat()
            except OSError:
                continue
            identity = (file_stat.st_dev, file_stat.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            blocks = getattr(file_stat, "st_blocks", None)
            total += blocks * 512 if blocks is not None else file_stat.st_size
    return total


def format_storage_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB"):
        value /= 1024
        if value < 1024:
            return f"{value:.1f} {unit}"
    return f"{value / 1024:.1f} TB"


def normalize_changes(message: str) -> List[str]:
    changes = []
    for line in message.splitlines():
        value = line.strip()
        if value.startswith(("-", "*")):
            value = value[1:].strip()
        if value:
            changes.append(value)
    return changes


def workspace_version_message(root: Path, version: str) -> Optional[str]:
    """Read only the requested RST release section, without changing the file."""
    version = canonical_version(version)
    parsed = parse_version_tag(version)
    if not parsed:
        return None
    try:
        lines = (root / WORKSPACE_CHANGELOG).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return None

    def is_heading(index: int) -> bool:
        title = lines[index].strip()
        underline = lines[index + 1].strip() if index + 1 < len(lines) else ""
        return bool(
            title and not lines[index][0].isspace()
            and len(underline) >= max(3, len(title))
            and re.fullmatch(r"([=\-~^\"'+#*`:])\1+", underline)
        )

    for index, line in enumerate(lines):
        heading = re.fullmatch(r"(.+?)\s+\(\d{4}-\d{2}-\d{2}\)", line.strip())
        expected = {display_version(version), version}
        if parsed[0] is None:
            expected.add(parsed[1][1:])
        if not heading or heading.group(1) not in expected or not is_heading(index):
            continue
        changes: List[str] = []
        for body_index in range(index + 2, len(lines)):
            if is_heading(body_index):
                break
            body = lines[body_index]
            bullet = re.match(r"^[*+-]\s+(.+)$", body)
            if bullet:
                changes.append(bullet.group(1).strip())
            elif body[:1].isspace() and body.strip() and changes:
                changes[-1] += " " + body.strip()
        return "\n".join(changes)
    return None


def workspace_gitignore_template_path() -> Path:
    source = Path(__file__).resolve()
    for candidate in (source.with_name("workspace.gitignore"), source.parents[1] / "data" / "workspace.gitignore"):
        if candidate.is_file():
            return candidate
    raise GitError("找不到工作区忽略规则模板 workspace.gitignore，请检查安装文件。")


def append_generated_ignore_rules(content: bytes) -> bytes:
    newline = b"\r\n" if b"\r\n" in content else (b"\r" if b"\r" in content else b"\n")
    for name in WORKSPACE_GENERATED_FILES:
        rule = ("/" + name).encode("utf-8")
        # Rules after a negation must win too.
        lines = content.splitlines()
        relevant = [line for line in lines if line == rule or line.startswith(b"!")]
        if not relevant or relevant[-1] != rule:
            separator = b"" if not content or content.endswith((b"\n", b"\r")) else newline
            content += separator + rule + newline
    return content


def prepare_workspace_release_files(root: Path) -> List[str]:
    """Create the local notes template and return changed files to publish."""
    for name in WORKSPACE_GENERATED_FILES:
        GitRepository._validate_changelog_destination(root / name)
    changelog = root / WORKSPACE_CHANGELOG
    if changelog.is_symlink() or (changelog.exists() and not changelog.is_file()):
        raise GitError("无法创建 CHANGELOG.rst：根目录同名路径必须是普通文件。")
    gitignore = root / ".gitignore"
    if gitignore.is_symlink() or (gitignore.exists() and not gitignore.is_file()):
        raise GitError("无法更新 .gitignore：根目录 .gitignore 必须是普通文件。")
    template = workspace_gitignore_template_path() if not gitignore.exists() else None
    if not changelog.exists() and not changelog.is_symlink():
        title = f"Changelog for {root.name}"
        marker = "^" * max(39, len(title))
        heading = f"0.0.1 ({date.today().isoformat()})"
        changelog.write_text(
            f"{marker}\n{title}\n{marker}\n\n"
            ".. 在下方添加版本节，例如（去掉示例前的注释标记）：\n..\n"
            f"..    {heading}\n..    {'-' * len(heading)}\n..    * 改动内容\n",
            encoding="utf-8",
        )
    if not gitignore.exists():
        shutil.copyfile(template, gitignore)
        gitignore.write_bytes(append_generated_ignore_rules(gitignore.read_bytes()))
        return [".gitignore"]
    content = gitignore.read_bytes()
    updated = append_generated_ignore_rules(content)
    if content != updated:
        gitignore.write_bytes(updated)
        return [".gitignore"]
    return []


def validate_selected_files(root: Path, selected_files: Sequence[str]) -> List[str]:
    selected = []
    root = root.resolve()
    for relative in sorted(set(selected_files)):
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            continue
        path = root / relative_path
        if path.is_symlink():
            selected.append(relative_path.as_posix())
            continue
        resolved = path.resolve()
        if root not in resolved.parents or not resolved.is_file():
            continue
        selected.append(relative_path.as_posix())
    return selected


def scan_workspace_files(path: Path) -> List[str]:
    root = path.resolve()
    files: List[str] = []
    for current, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories if name not in DEFAULT_EXCLUDED_DIRECTORIES]
        current_path = Path(current)
        for filename in filenames:
            absolute = current_path / filename
            relative = absolute.relative_to(root).as_posix()
            files.append(relative)
    return sorted(files)


def top_level_package_groups(
    path: Path, deleted_files: Sequence[str] = ()
) -> Dict[str, List[str]]:
    root = path.resolve()
    groups: Dict[str, List[str]] = {}
    for entry in sorted(root.iterdir(), key=lambda item: item.name.lower()):
        if entry.name in DEFAULT_EXCLUDED_DIRECTORIES:
            continue
        if entry.is_dir() and not entry.is_symlink():
            nested = scan_workspace_files(entry)
            if nested:
                groups[f"{entry.name}/"] = [f"{entry.name}/{item}" for item in nested]
        elif entry.is_file() or entry.is_symlink():
            groups[entry.name] = [entry.name]
    allowed = set(filter_workspace_paths(root, [item for paths in groups.values() for item in paths]))
    groups = {entry: [item for item in paths if item in allowed]
              for entry, paths in groups.items() if any(item in allowed for item in paths)}
    # Add deletions after filtering: ignored remnants must not hide their scope.
    for relative in filter_workspace_paths(root, deleted_files):
        parts = Path(relative).parts
        if parts:
            entry = parts[0]
            if entry in groups or entry + "/" in groups:
                continue
            groups[entry + "/" if len(parts) > 1 else entry] = []
    return dict(sorted(groups.items(), key=lambda item: item[0].lower()))


def ignored_paths_from_git(output: bytes) -> set:
    # check-ignore also reports matching !patterns. Only positive matches exclude.
    fields = output.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 4:
        raise GitError("Git 忽略规则响应不完整。")
    return {fields[index + 3].decode("utf-8", errors="surrogateescape")
            for index in range(0, len(fields), 4)
            if fields[index + 2] and not fields[index + 2].startswith(b"!")}


def filter_workspace_paths(root: Path, paths: Sequence[str]) -> List[str]:
    """Use Git itself, including before a standalone workspace is enabled."""
    if not paths:
        return []
    if os.path.lexists(str(root / ".git")):
        return GitRepository(root).filter_ignored(paths)
    with tempfile.TemporaryDirectory(prefix="cvm-ignore-") as temporary:
        environment = os.environ.copy()
        # Keep all metadata outside the source, including when it has a parent repo.
        for key in tuple(environment):
            if key.startswith("GIT_"):
                environment.pop(key)
        git_directory = Path(temporary) / "repository.git"
        result = subprocess.run(["git", "init", "--bare", "-q", str(git_directory)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
        if result.returncode:
            raise GitError("无法建立临时 Git 忽略规则解析环境。")
        environment.update(GIT_DIR=str(git_directory), GIT_WORK_TREE=str(root))
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.bare=false", "check-ignore",
             "--no-index", "--verbose", "--stdin", "-z"],
            input=("\0".join(paths) + ("\0" if paths else "")).encode("utf-8", "surrogateescape"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
        if result.returncode not in (0, 1):
            raise GitError(result.stderr.decode("utf-8", errors="replace") or "无法读取 Git 忽略规则。")
        ignored = ignored_paths_from_git(result.stdout)
        return [item for item in paths if item not in ignored and item not in WORKSPACE_GENERATED_FILES]


def expand_package_groups(
    groups: Dict[str, List[str]], selected_entries: Sequence[str]
) -> List[str]:
    files = set()
    for entry in selected_entries:
        files.update(groups.get(entry, []))
    return sorted(files)


def top_level_groups_for_paths(
    groups: Dict[str, List[str]], paths: Sequence[str]
) -> List[str]:
    selected_paths = set(paths)
    entries = []
    for entry, files in groups.items():
        prefix = entry if entry.endswith("/") else None
        if any(path in selected_paths for path in files):
            entries.append(entry)
        elif prefix and any(path.startswith(prefix) for path in selected_paths):
            entries.append(entry)
        elif not prefix and entry in selected_paths:
            entries.append(entry)
    return entries


def validate_top_level_scopes(scopes: Sequence[str]) -> List[str]:
    validated = []
    for scope in scopes:
        value = scope.rstrip("/")
        path = Path(value)
        if value and not path.is_absolute() and len(path.parts) == 1 and ".." not in path.parts:
            validated.append(value)
    return sorted(set(validated))


def reference_folder_name(reference: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", reference).strip("._")
    return cleaned or fallback


def bundled_bcompare_sessions_path() -> Path:
    """Locate the BCSessions.xml shipped with the source tree or package."""
    source = Path(__file__).resolve()
    candidates = (
        source.parent / "bcompare" / "BCSessions.xml",
        source.parents[1] / "data" / "bcompare" / "BCSessions.xml",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise GitError("软件缺少 Beyond Compare 默认配置文件。")


def prepare_bcompare_config(temporary_root: Path, *, merge_review: bool = False) -> Path:
    # BCSessions.xml is shipped with this application so the comparison rules
    # do not depend on whichever workspace or user session was opened first.
    template = bundled_bcompare_sessions_path()
    config_home = temporary_root / "config"
    target = config_home / "bcompare"
    source_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    source = source_home / "bcompare"
    if source.is_dir():
        shutil.copytree(
            source,
            target,
            # Sessions contain user-specific paths and rules.  They are
            # replaced below so every workspace gets the same compare setup.
            ignore=shutil.ignore_patterns(
                "BCLOCK_*",
                "BcCrashReport-*.log",
                "BCSessions.xml",
                "BCSessions.xml.bak",
            ),
        )
    else:
        target.mkdir(parents=True, exist_ok=True)

    sessions_path = target / "BCSessions.xml"
    shutil.copyfile(template, sessions_path)
    if merge_review:
        document = ET.parse(sessions_path)
        session = document.find(".//TDirCompareSession")
        settings = {"UseContentComparison": "True", "ContentCompareKind": "ccBinary",
                    "ContentCompareSkipSame": "False", "UseTimestampComparison": "False",
                    "UseCaseSensitiveComparison": "True", "NormalizedAlignment": "False"}
        for name, value in settings.items():
            node = session.find("./Rules/" + name)
            if node is None:
                node = ET.SubElement(session.find("Rules"), name)
            node.set("Value", value)
        session.find("./Filters/NameFilter").set("Value", "*;*")
        document.write(sessions_path, encoding="UTF-8", xml_declaration=True)
    return config_home


def ensure_git_identity(
    repository: GitRepository, config_file: Optional[Path] = None,
) -> None:
    name, email = effective_git_identity(repository, config_file)
    repository.run(["config", "user.name", name])
    repository.run(["config", "user.email", email])


def create_repository(path: Path) -> GitRepository:
    root = path.expanduser().resolve()
    result = subprocess.run(
        ["git", "-C", str(root), "init", "-q"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "无法启用版本管理。")
    repository = GitRepository(root)
    repository.run(["symbolic-ref", "HEAD", "refs/heads/main"])
    return repository


def initialize_repository(
    path: Path, version: str, message: str, selected_files: Sequence[str],
    config_file: Optional[Path] = None,
) -> GitRepository:
    selected = validate_selected_files(path.expanduser().resolve(), selected_files)
    if not selected:
        raise GitError("至少选择一个需要封装的文件。")
    repository = create_repository(path)
    ensure_git_identity(repository, config_file)
    repository.save_version(
        version, message, selected,
    )
    return repository


class FileSelectionDialog(Gtk.Dialog):
    def __init__(
        self,
        parent: Gtk.Window,
        files: Sequence[str],
        selected_files: Sequence[str],
        changed_files: Sequence[str],
        title: str = "选择版本封装文件",
        deleted_entries: Sequence[str] = (),
        ignored_removals: Sequence[str] = (),
    ):
        super().__init__(title=title, transient_for=parent, modal=True)
        self.set_default_size(820, 620)
        self.add_buttons("取消", Gtk.ResponseType.CANCEL, "继续", Gtk.ResponseType.OK)
        selected = set(selected_files)
        changed = set(changed_files)
        deleted = set(deleted_entries)

        content = self.get_content_area()
        content.set_spacing(8)
        content.set_border_width(12)

        if ignored_removals:
            hint = Gtk.Label(
                label=f"新版本将停止跟踪 {len(ignored_removals)} 个已被忽略的文件，本地文件保留。",
                xalign=0,
            )
            hint.set_line_wrap(True)
            hint.set_tooltip_text("\n".join(ignored_removals))
            content.pack_start(hint, False, False, 0)

        if deleted:
            hint = Gtk.Label(
                label="勾选“已删除”项会将删除记录写入版本。", xalign=0
            )
            content.pack_start(hint, False, False, 0)

        search = Gtk.SearchEntry()
        search.set_placeholder_text("搜索文件路径")
        content.pack_start(search, False, False, 0)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        all_button = Gtk.Button(label="全选")
        none_button = Gtk.Button(label="取消全选")
        changed_button = Gtk.Button(label="只选修改")
        controls.pack_start(all_button, False, False, 0)
        controls.pack_start(none_button, False, False, 0)
        controls.pack_start(changed_button, False, False, 0)
        self.count_label = Gtk.Label(xalign=1)
        controls.pack_end(self.count_label, False, False, 0)
        content.pack_start(controls, False, False, 0)

        self.store = Gtk.ListStore(bool, str, str, bool)
        for path in files:
            is_changed = path in changed
            item_type = "目录" if path.endswith("/") else "文件"
            status = "已删除" if path in deleted else ("已修改" if is_changed else item_type)
            self.store.append(
                [path in selected, status, path, is_changed]
            )
        self.filter = self.store.filter_new()
        self.search_text = ""
        self.filter.set_visible_func(self._filter_visible)

        tree = Gtk.TreeView(model=self.filter)
        toggle = Gtk.CellRendererToggle()
        toggle.connect("toggled", self._toggle_file)
        tree.append_column(Gtk.TreeViewColumn("封装", toggle, active=0))
        tree.append_column(Gtk.TreeViewColumn("状态", Gtk.CellRendererText(), text=1))
        path_column = Gtk.TreeViewColumn("文件", Gtk.CellRendererText(), text=2)
        path_column.set_expand(True)
        tree.append_column(path_column)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(tree)
        content.pack_start(scroll, True, True, 0)

        search.connect("search-changed", self._search_changed)
        all_button.connect("clicked", lambda _button: self._select_mode("all"))
        none_button.connect("clicked", lambda _button: self._select_mode("none"))
        changed_button.connect("clicked", lambda _button: self._select_mode("changed"))
        self._update_count()

    def _filter_visible(self, model, tree_iter, _data=None) -> bool:
        if not self.search_text:
            return True
        return self.search_text in model.get_value(tree_iter, 2).lower()

    def _search_changed(self, entry: Gtk.SearchEntry) -> None:
        self.search_text = entry.get_text().strip().lower()
        self.filter.refilter()

    def _toggle_file(self, _renderer, filtered_path: str) -> None:
        filtered_iter = self.filter.get_iter(filtered_path)
        child_iter = self.filter.convert_iter_to_child_iter(filtered_iter)
        self.store.set_value(child_iter, 0, not self.store.get_value(child_iter, 0))
        self._update_count()

    def _select_mode(self, mode: str) -> None:
        tree_iter = self.store.get_iter_first()
        while tree_iter:
            if mode == "all":
                value = True
            elif mode == "changed":
                value = self.store.get_value(tree_iter, 3)
            else:
                value = False
            self.store.set_value(tree_iter, 0, value)
            tree_iter = self.store.iter_next(tree_iter)
        self._update_count()

    def _update_count(self) -> None:
        selected = sum(1 for row in self.store if row[0])
        self.count_label.set_text(f"已选择 {selected} / {len(self.store)}")

    def selected_files(self) -> List[str]:
        return [row[2] for row in self.store if row[0]]


class SoftwareReleaseDialog(Gtk.Dialog):
    def __init__(self, parent):
        super().__init__(title="发布软件到 GitHub", transient_for=parent, modal=False)
        self.set_destroy_with_parent(True)
        self.set_default_size(760, 740)
        self.alive = True
        self.busy = False
        self.cancel = threading.Event()
        self.batch: Optional[SoftwareReleaseBatch] = None
        self.workspace_repository = getattr(parent, "repository", None)
        self.timer: Optional[int] = None
        self.add_button("关闭", Gtk.ResponseType.CLOSE)
        self.add_button("取消操作", Gtk.ResponseType.CANCEL)
        self.add_button("检查并发布", Gtk.ResponseType.OK)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.get_content_area().pack_start(scroll, True, True, 0)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scroll.add(content)
        content.set_border_width(16)
        content.set_spacing(10)
        workspace = self.workspace_repository.path if self.workspace_repository else getattr(parent, "workspace_path", "")
        workspace_label = Gtk.Label(label="所属工作空间：" + str(workspace), xalign=0)
        workspace_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        workspace_label.set_tooltip_text(str(workspace))
        content.pack_start(workspace_label, False, False, 0)
        self.inputs = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        content.pack_start(self.inputs, False, False, 0)
        target_row = Gtk.Box(spacing=8)
        target_row.pack_start(Gtk.Label(label="目标仓库", xalign=0), False, False, 0)
        self.repository_combo = Gtk.ComboBoxText.new_with_entry()
        self.repository_entry = self.repository_combo.get_child()
        self.repository_entry.set_placeholder_text("owner/repo 或 https://github.com/owner/repo/releases")
        self.repository_combo.set_tooltip_text("选择本工作空间成功发布过的仓库，或直接输入新目标")
        target_row.pack_start(self.repository_combo, True, True, 0)
        self.create_repository_button = Gtk.Button(label="创建发行仓库")
        self.create_repository_button.set_tooltip_text("使用当前 GitHub 登录创建空的发行仓库")
        self.create_repository_button.connect("clicked", self._create_repository)
        target_row.pack_start(self.create_repository_button, False, False, 0)
        self.inputs.pack_start(target_row, False, False, 0)
        self.visibility_label = Gtk.Label(label="目标可见性：预检查后显示", xalign=0)
        self.visibility_label.set_line_wrap(True)
        self.inputs.pack_start(self.visibility_label, False, False, 0)
        auth_row = Gtk.Box(spacing=8)
        self.auth_label = Gtk.Label(label="尚未检查 GitHub 登录", xalign=0)
        auth_row.pack_start(self.auth_label, True, True, 0)
        for text, login in (("检查登录", False), ("登录 GitHub", True)):
            button = Gtk.Button(label=text)
            button.connect("clicked", self._login, login)
            auth_row.pack_start(button, False, False, 0)
        self.inputs.pack_start(auth_row, False, False, 0)
        self.chooser = Gtk.Button(label="选择 deb（可多选不同架构）")
        self.chooser.connect("clicked", self._select_package)
        self.inputs.pack_start(self.chooser, False, False, 0)
        self.package_details = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        package_scroll = Gtk.ScrolledWindow()
        package_scroll.set_min_content_height(72)
        package_scroll.set_max_content_height(96)
        package_scroll.add(self.package_details)
        self.inputs.pack_start(package_scroll, False, False, 0)
        self.version_entry = Gtk.Entry(editable=False)
        self.version_entry.set_placeholder_text("选择 deb 后读取版本和远程标签")
        self.inputs.pack_start(self.version_entry, False, False, 0)
        self.title_entry = Gtk.Entry()
        self.title_entry.set_placeholder_text("发行标题")
        self.inputs.pack_start(self.title_entry, False, False, 0)
        self.inputs.pack_start(Gtk.Label(label="更新说明", xalign=0), False, False, 0)
        self.notes = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
        notes_scroll = Gtk.ScrolledWindow()
        notes_scroll.set_min_content_height(130)
        notes_scroll.add(self.notes)
        self.inputs.pack_start(notes_scroll, True, True, 0)
        self.progress = Gtk.ProgressBar(show_text=True)
        content.pack_start(self.progress, False, False, 0)
        self.details = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        details_scroll = Gtk.ScrolledWindow()
        details_scroll.set_min_content_height(100)
        details_scroll.add(self.details)
        content.pack_start(details_scroll, True, True, 0)
        self.link = Gtk.LinkButton.new_with_label("https://github.com", "打开 GitHub Releases")
        content.pack_start(self.link, False, False, 0)
        self.repository_entry.connect("changed", self._target_changed)
        self.connect("response", self._response)
        self.connect("delete-event", self._delete)
        self.connect("destroy", self._destroyed)
        self.show_all()
        message = (software_release_dependency_message()
                   or "请选择已构建的 deb，并填写更新说明。首次使用请在浏览器完成 GitHub CLI 登录。")
        try:
            if self.workspace_repository:
                self._refresh_repository_choices(self.workspace_repository.release_repository())
            self._target_changed()
        except GitError as error:
            message += "\n\n" + str(error)
        self._sensitivity()
        self._message(message)

    def _message(self, text: str) -> None:
        self.details.get_buffer().set_text(text)

    def _refresh_repository_choices(self, repository: str) -> None:
        history = self.workspace_repository.release_repository_history()
        self.repository_combo.remove_all()
        for item in history:
            self.repository_combo.append_text(item)
        self.repository_entry.set_text(repository)

    def _target_changed(self, *_args) -> None:
        self.visibility_label.set_text("目标可见性：预检查后显示")
        self.link.set_label("打开 GitHub Releases")
        try:
            repository = validate_release_repository(self.repository_entry.get_text())
            self.link.set_uri(f"https://github.com/{repository}/releases")
            self.link.set_sensitive(True)
        except GitError:
            self.link.set_sensitive(False)
        self._sensitivity()

    def _sensitivity(self) -> None:
        self.inputs.set_sensitive(not self.busy)
        try:
            validate_release_repository(self.repository_entry.get_text())
            valid_target = True
        except GitError:
            valid_target = False
        self.create_repository_button.set_sensitive(not self.busy and valid_target)
        self.get_widget_for_response(Gtk.ResponseType.OK).set_sensitive(
            not self.busy and self.batch is not None and valid_target)
        self.get_widget_for_response(Gtk.ResponseType.CANCEL).set_sensitive(self.busy and not self.cancel.is_set())

    def _pulse(self) -> bool:
        if self.alive and self.busy:
            self.progress.pulse()
            return True
        self.timer = None
        return False

    def _worker(self, operation, callback) -> None:
        parent = self.get_transient_for()
        if parent is not None and getattr(parent, "update_installing", False):
            self._message("软件正在安装更新，请等待安装完成后再发布。")
            return
        self.busy = True
        self.cancel = threading.Event()
        self._sensitivity()
        if self.timer is None:
            self.timer = GLib.timeout_add(250, self._pulse)
        cancel = self.cancel
        def worker():
            try:
                result, error = operation(cancel), ""
            except Exception as exception:
                result, error = None, str(exception)
            GLib.idle_add(deliver, result, error)
        def deliver(result, error):
            if self.alive:
                callback(result, error)
            else:
                if isinstance(result, SoftwareReleaseBatch):
                    result.cleanup()
                if self.batch is not None:
                    self.batch.cleanup()
            return False
        threading.Thread(target=worker, daemon=False).start()

    def _finish(self, message: str) -> None:
        self.busy = False
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
        self._sensitivity()
        self._message(message)

    def _login(self, _button, login: bool) -> None:
        if self.busy:
            return
        self._message("请在打开的终端和浏览器完成登录…" if login else "正在检查 GitHub CLI 登录…")
        self._worker(lambda cancel: (SoftwareReleasePublisher(cancel=cancel).login() if login
                                    else SoftwareReleasePublisher(cancel=cancel).authentication()), self._login_done)

    def _login_done(self, account, error: str) -> None:
        self.auth_label.set_text("已登录：" + account if not error else "GitHub 登录尚未确认")
        self._finish(error or "已确认 GitHub 登录，可选择升级包并发布。")

    def _create_repository(self, _button) -> None:
        if self.busy:
            return
        try:
            repository = validate_release_repository(self.repository_entry.get_text())
        except GitError as error:
            self._message(str(error))
            return
        self.repository_entry.set_text(repository)
        self._message("正在检查 GitHub 登录和目标仓库是否存在…")
        self._worker(lambda cancel: SoftwareReleasePublisher(repository, cancel, self._progress)
                     .preview_repository_creation(), self._repository_creation_ready)

    def _repository_creation_ready(self, plan, error: str) -> None:
        if error:
            self._finish(error)
            return
        if self.cancel.is_set():
            self._finish("创建预检查已取消，尚未发送仓库创建请求。")
            return
        self.auth_label.set_text("已登录：" + plan.account)
        confirmation = Gtk.Dialog(title="创建 GitHub 发行仓库", transient_for=self, modal=True)
        confirmation.set_destroy_with_parent(True)
        confirmation.set_default_size(520, -1)
        confirmation.add_buttons("取消", Gtk.ResponseType.CANCEL, "创建仓库", Gtk.ResponseType.OK)
        content = confirmation.get_content_area()
        content.set_border_width(16)
        content.set_spacing(12)
        identity = Gtk.Label(label=f"登录账号：{plan.account}\n目标仓库：{plan.repository}", xalign=0)
        identity.set_selectable(True)
        identity.set_line_wrap(True)
        identity.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        identity.set_max_width_chars(64)
        content.pack_start(identity, False, False, 0)
        explanation = Gtk.Label(
            label="GitHub 未找到该仓库，或当前账号无权访问。确认后将尝试创建空的远程发行仓库；"
                  "README 初始化和版本信息会在后续发布时另行确认。", xalign=0)
        explanation.set_line_wrap(True)
        explanation.set_max_width_chars(64)
        content.pack_start(explanation, False, False, 0)
        row = Gtk.Box(spacing=8)
        row.pack_start(Gtk.Label(label="仓库可见性", xalign=0), False, False, 0)
        visibility = Gtk.ComboBoxText()
        visibility.append("public", "公开")
        visibility.append("private", "私有")
        visibility.set_active_id("public")
        row.pack_start(visibility, False, False, 0)
        content.pack_start(row, False, False, 0)
        hint = Gtk.Label(label="公开：用户可免登录下载安装包。\n私有：用户下载也需要 GitHub 授权。", xalign=0)
        hint.set_line_wrap(True)
        hint.set_max_width_chars(64)
        content.pack_start(hint, False, False, 0)
        confirmation.show_all()
        response = confirmation.run()
        private = visibility.get_active_id() == "private" if self.alive else False
        confirmation.destroy()
        if not self.alive:
            return
        if response != Gtk.ResponseType.OK or self.cancel.is_set():
            self._finish("已取消创建确认，尚未发送仓库创建请求。")
            return
        plan = replace(plan, private=private)
        self._message("正在重新核对账号和目标，然后创建发行仓库…")
        self._worker(lambda cancel: SoftwareReleasePublisher(plan.repository, cancel, self._progress)
                     .create_repository(plan), self._repository_created)

    def _repository_created(self, result, error: str) -> None:
        if error:
            self._finish(error)
            return
        if result.target is not None:
            self.repository_entry.set_text(result.target.repository)
            visibility = ("私有：升级客户端下载也需要 GitHub 授权。" if result.target.private
                          else "公开：用户可免登录读取发行信息和下载安装包。")
            self.visibility_label.set_text("目标可见性：" + visibility)
        self.link.set_uri(result.url)
        self.link.set_label("打开发行仓库" if result.target is not None else "打开网页核对创建结果")
        self.link.set_sensitive(True)
        self._finish(result.message + "\n" + result.url)

    def _select_package(self, _button) -> None:
        if self.busy:
            return
        chooser = Gtk.FileChooserDialog(title="选择同一软件、同一版本的 deb（可多选架构）",
                                        transient_for=self, action=Gtk.FileChooserAction.OPEN)
        chooser.add_buttons("取消", Gtk.ResponseType.CANCEL, "选择", Gtk.ResponseType.OK)
        chooser.set_select_multiple(True)
        package_filter = Gtk.FileFilter()
        package_filter.set_name("Debian 软件包 (*.deb)")
        package_filter.add_pattern("*.deb")
        chooser.add_filter(package_filter)
        response = chooser.run()
        sources = tuple(Path(filename) for filename in chooser.get_filenames())
        chooser.destroy()
        if response != Gtk.ResponseType.OK or not sources or not self.alive:
            return
        self._message("正在固定升级包副本并校验…")
        self._worker(lambda cancel: prepare_software_release_batch(sources, cancel), self._package_ready)

    def _package_ready(self, batch, error: str) -> None:
        if self.batch is not None:
            self.batch.cleanup()
        self.batch = batch
        self._target_changed()
        self.progress.set_fraction(0)
        self.version_entry.set_text(batch.tag if batch else "")
        text = ""
        if batch:
            self.title_entry.set_text(batch.packages[0].name + " " + batch.version)
            text = "\n".join(f"包内信息：包名 {package.name}；版本 {package.version}；架构 {package.architecture}\n"
                             + "\n".join(f"  附件：{path.name}（{format_storage_size(path.stat().st_size)}）"
                                         for path in package.assets) for package in batch.packages)
        self.package_details.get_buffer().set_text(text)
        self._finish(error or f"已准备 {len(batch.packages)} 个 deb 及各自 SHA-256 校验文件。")

    def _progress(self, message: str, fraction: float) -> None:
        def deliver():
            if self.alive:
                self.progress.set_text(message)
                self.progress.set_fraction(fraction)
            return False
        GLib.idle_add(deliver)

    def _response(self, _dialog, response: int) -> None:
        if self.busy:
            if response in (Gtk.ResponseType.CLOSE, Gtk.ResponseType.DELETE_EVENT, Gtk.ResponseType.CANCEL):
                self.cancel.set()
                self._message("正在停止操作；若整版替换已开始，部分附件修改会保留；已发出的发布请求将先核实结果。")
                self._sensitivity()
            return
        if response == Gtk.ResponseType.OK and self.batch is not None:
            try:
                repository = validate_release_repository(self.repository_entry.get_text())
            except GitError as error:
                self._message(str(error))
                return
            self.repository_entry.set_text(repository)
            buffer = self.notes.get_buffer()
            notes = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
            batch, title = self.batch, self.title_entry.get_text()
            self._message("正在检查远程标签、已有 Release、权限和最新正式版…")
            self._worker(lambda cancel: SoftwareReleasePublisher(repository, cancel, self._progress)
                         .preview(batch, title, notes), self._preview_ready)
        elif response != Gtk.ResponseType.CANCEL:
            self.destroy()

    def _preview_ready(self, plan, error: str) -> None:
        if error:
            self._finish(error)
            return
        if self.cancel.is_set():
            self._finish("预检查已取消，尚未修改远程发行。")
            return
        batch = plan.batch
        visibility = ("私有：升级客户端下载也需要 GitHub 授权。" if plan.target.private
                      else "公开：用户可免登录读取发行信息和下载安装包。")
        self.visibility_label.set_text("目标可见性：" + visibility)
        setup = ""
        if not plan.tag_oid:
            if not plan.target.branch_oid:
                setup += "将初始化空仓库，仅创建发行 README 和初始提交。\n"
            setup += (f"将创建标签 {batch.tag}，目标："
                      + (plan.target.branch_oid or "新建的初始提交") + "。\n")
        if plan.existing_release is not None:
            existing = plan.existing_release
            release_kind = "草稿" if existing.draft else ("预发布版" if existing.prerelease else "正式版")
            old_assets = "\n".join(
                f"  {asset.name}（{format_storage_size(asset.size)}）" for asset in existing.assets
            ) or "  （无附件）"
            existing_summary = (f"将整版替换已有{release_kind}：{existing.url}\n"
                                "以下现有附件都会删除，再上传本次所选附件：\n"
                                f"{old_assets}\n"
                                "随后使用以下标题和更新说明发布为正式版。\n"
                                "替换期间 Release 可能暂时缺少部分附件；失败或取消后请打开网页核对。\n")
            if plan.latest is not None and not plan.make_latest:
                existing_summary += (f"该版本低于当前最新正式版 {plan.latest.tag}，"
                                     "替换后不会改变 latest。\n")
            confirmation_title = "确认整版替换并发布软件到 GitHub？"
        else:
            existing_summary = "将创建新草稿，附件齐全后发布正式版。\n"
            confirmation_title = "确认发布软件到 GitHub？"
        confirmation = Gtk.MessageDialog(transient_for=self, modal=True, buttons=Gtk.ButtonsType.OK_CANCEL,
                                         message_type=Gtk.MessageType.QUESTION, text=confirmation_title)
        confirmation.format_secondary_text(
            f"目标：{plan.target.repository}\n{visibility}\n版本：{batch.tag}\n"
            + (f"标签对象：{plan.tag_oid}\n代码提交：{plan.commit_oid}\n" if plan.tag_oid else setup)
            + existing_summary
            + "附件：\n" + "\n".join(f"{path.name}（{format_storage_size(path.stat().st_size)}）"
                                        for path in batch.assets) + "\n"
            + f"标题：{plan.title}\n\n{plan.notes}")
        response = confirmation.run()
        confirmation.destroy()
        if not self.alive:
            return
        if response != Gtk.ResponseType.OK or self.cancel.is_set():
            self._finish("已取消发布确认，尚未修改远程发行。")
            return
        workspace = self.workspace_repository
        def publish(cancel):
            result = SoftwareReleasePublisher(plan.target.repository, cancel, self._progress).publish(plan)
            if result.confirmed and workspace is not None:
                try:
                    workspace.record_release_repository(plan.target.repository)
                except Exception as exception:
                    result = replace(result, message=result.message
                                     + f"\n正式 Release 已发布，但发布目标历史保存失败：{exception}。"
                                     + f"下次请手动填写 {plan.target.repository}。")
            return result
        self._worker(publish, lambda result, error: self._published(result, error, plan.target.repository))

    def _published(self, result, error: str, repository: str = "") -> None:
        message = error or (result.message + "\n" + result.url)
        if result is not None:
            if result.confirmed and repository and self.workspace_repository is not None:
                try:
                    visibility = self.visibility_label.get_text()
                    self._refresh_repository_choices(repository)
                    self.visibility_label.set_text(visibility)
                except GitError as exception:
                    message += f"\n目标历史列表刷新失败：{exception}。请重新打开发布窗口。"
            self.link.set_uri(result.url)
            self.link.set_label("打开已发布版本" if result.confirmed else "打开网页核对发布结果")
        self._finish(message)

    def _delete(self, *_args) -> bool:
        if self.busy:
            self._response(self, Gtk.ResponseType.CLOSE)
            return True
        return False

    def _destroyed(self, _dialog) -> None:
        self.alive = False
        self.cancel.set()
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
        if self.batch is not None and not self.busy:
            self.batch.cleanup()


@dataclass(frozen=True)
class _HistoryClickSnapshot:
    repository: GitRepository
    entry: HistoryEntry
    column: Gtk.TreeViewColumn
    selected: Tuple[HistoryEntry, ...]
    time: int
    x: float
    y: float


class VersionManagerWindow(Gtk.ApplicationWindow):
    _style_providers: Dict[Gdk.Screen, Gtk.CssProvider] = {}

    def __init__(self, application: Gtk.Application, initial_path: Optional[Path] = None):
        super().__init__(application=application, title=APP_NAME)
        self.get_style_context().add_class("version-manager-app")
        self.window_settings_path = settings_file_path()
        width, height, self.window_maximized = window_settings(self.window_settings_path)
        self.window_normal_size = (width, height)
        self.saved_window_settings = (width, height, self.window_maximized)
        self.window_settings_timer: Optional[int] = None
        self.set_default_size(width, height)
        self.set_icon_name("code-version-manager")
        self.repository: Optional[GitRepository] = None
        self.workspace_path: Optional[Path] = initial_path.expanduser().resolve() if initial_path else None
        self.workspace_common_directory: Optional[Path] = None
        self.workspace_loaded = False
        self.history_entries: List[HistoryEntry] = []
        self.history_selection_order: List[int] = []
        self.history_click: Optional[_HistoryClickSnapshot] = None
        self.updating_history_selection = False
        self.operation_logs: Dict[Path, List[OperationLogEntry]] = {}
        self.log_window: Optional[Gtk.Window] = None
        self.changelog_download_button: Optional[Gtk.Button] = None
        self.info_mode = ""
        self.busy = False
        self.background_timer: Optional[int] = None
        self.remote_status_generation = 0
        self.remote_checks_running = 0
        self.remote_status_snapshot: Optional[RemoteSyncSnapshot] = None
        self.remote_status = RemoteSyncStatus("unavailable", "尚未检查远程状态。")
        self.remote_sync_error: Optional[str] = None
        self.branch_generation = 0
        self.remote_branch_url = ""
        self.remote_branch_choices: List[BranchInfo] = []
        self.branch_choices: Dict[str, BranchChoice] = {}
        self.updating_branch_choices = False
        self.updating_history_scope = False
        self.update_alive = True
        self.background_alive = True
        self.background_generation = 0
        self.update_checking = False
        self.update_manual_check = False
        self.update_retry_until = application_update_retry_until()
        self.update_retry_warning = ""
        self.update_downloading = False
        self.update_installing = False
        self.software_release_dialog: Optional[SoftwareReleaseDialog] = None
        self.update_release: Optional[ApplicationRelease] = None
        self.downloaded_update: Optional[DownloadedApplicationUpdate] = None
        self.update_cancel = threading.Event()
        self.update_dialog: Optional[Gtk.Dialog] = None
        self.help_dialog: Optional[Gtk.Dialog] = None
        self.update_timer: Optional[int] = None
        self.connect("map", self._schedule_application_update)
        self.connect("delete-event", lambda *_args: self.busy or self._application_installing() or self.update_installing or bool(
            self.software_release_dialog is not None and self.software_release_dialog.busy))
        self.connect("destroy", self._destroy_application_updates)
        self.connect("destroy", lambda _window: self._invalidate_requests())
        self.connect("configure-event", self._on_window_configure)
        self.connect("window-state-event", self._on_window_state)
        self.connect("destroy", self._flush_window_settings)

        self._build_header()
        self._install_workspace_drop_target()
        self._build_content()
        self._apply_style()
        if initial_path is not None:
            self.load_workspace(initial_path)
            if self.workspace_path is None:
                self.refresh(check_remote=False)
        else:
            self.refresh(check_remote=False)
        if self.window_maximized:
            self.maximize()

    def _on_window_configure(self, _window, _event) -> bool:
        if not self.get_mapped():
            return False
        native = self.get_window()
        state = native.get_state() if native is not None else 0
        if self.window_maximized or state & (
            Gdk.WindowState.MAXIMIZED | Gdk.WindowState.FULLSCREEN | Gdk.WindowState.ICONIFIED
        ):
            return False
        # Match set_default_size() coordinates; configure-event can include decorations.
        size = tuple(self.get_size())
        if size != self.window_normal_size and all(value > 0 for value in size):
            self.window_normal_size = size
            self._queue_window_settings()
        return False

    def _on_window_state(self, _window, event) -> bool:
        if event.changed_mask & Gdk.WindowState.MAXIMIZED:
            maximized = bool(event.new_window_state & Gdk.WindowState.MAXIMIZED)
            if maximized != self.window_maximized:
                self.window_maximized = maximized
                self._queue_window_settings()
        return False

    def _queue_window_settings(self) -> None:
        if self.window_settings_timer is not None:
            GLib.source_remove(self.window_settings_timer)
        self.window_settings_timer = GLib.timeout_add(400, self._save_window_settings)

    def _save_window_settings(self) -> bool:
        self.window_settings_timer = None
        settings = (*self.window_normal_size, self.window_maximized)
        if settings != self.saved_window_settings:
            try:
                save_window_settings(*settings, config_file=self.window_settings_path)
            except (OSError, configparser.Error, GitError) as error:
                print(f"无法保存窗口大小：{error}", file=sys.stderr)
            else:
                self.saved_window_settings = settings
        return False

    def _flush_window_settings(self, _window) -> None:
        if self.window_settings_timer is not None:
            GLib.source_remove(self.window_settings_timer)
        self._save_window_settings()

    def _build_header(self) -> None:
        header = Gtk.HeaderBar()
        header.get_style_context().add_class("app-header")
        self.header = header
        header.set_show_close_button(True)
        header.set_decoration_layout(":minimize,maximize,close")
        header.props.title = APP_NAME
        self.set_titlebar(header)

        self.help_button = Gtk.MenuButton(label="帮助")
        self.help_button.set_image(Gtk.Image.new_from_icon_name("help-browser-symbolic", Gtk.IconSize.BUTTON))
        self.help_button.set_always_show_image(True)
        self.help_button.set_tooltip_text("使用帮助、检查更新和关于")
        self.help_menu = Gtk.Menu()
        self.help_item = Gtk.MenuItem(label="使用帮助")
        self.help_menu.append(self.help_item)
        self.check_updates_item = Gtk.MenuItem(label="检查更新")
        self.help_menu.append(self.check_updates_item)
        self.help_menu.append(Gtk.SeparatorMenuItem())
        self.about_item = Gtk.MenuItem(label="关于")
        self.help_menu.append(self.about_item)
        self.help_item.connect("activate", self.on_help)
        self.check_updates_item.connect("activate", self.on_check_application_update)
        self.about_item.connect("activate", self.on_about)
        self.help_accel_group = Gtk.AccelGroup()
        self.add_accel_group(self.help_accel_group)
        key, modifiers = Gtk.accelerator_parse("F1")
        self.help_item.add_accelerator("activate", self.help_accel_group, key, modifiers, Gtk.AccelFlags.VISIBLE)
        self.help_menu.show_all()
        self.help_button.set_popup(self.help_menu)
        header.pack_end(self.help_button)

        self.update_notice = self._command_button(
            "发现软件更新", "software-update-available-symbolic", self.on_application_update_details
        )
        self.update_notice.show_all()
        self.update_notice.hide()
        self.update_notice.set_no_show_all(True)

        self.workspace_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.workspace_bar.get_style_context().add_class("workspace-bar")
        self.new_window_button = self._command_button(
            "新建窗口", "window-new-symbolic", self.on_new_window
        )
        self.new_window_button.set_tooltip_text("新建窗口（Ctrl+Shift+N）")
        self.workspace_bar.pack_start(self.new_window_button, False, False, 0)
        open_button = self._command_button(
            "打开工作空间", "folder-open-symbolic", self.on_open_workspace
        )
        self.workspace_bar.pack_start(open_button, False, False, 0)

        self.recent_button = Gtk.MenuButton(label="最近工作空间")
        self.recent_button.set_image(
            Gtk.Image.new_from_icon_name("document-open-recent-symbolic", Gtk.IconSize.BUTTON)
        )
        self.recent_button.set_always_show_image(True)
        self.recent_button.set_tooltip_text("打开最近工作空间")
        self.recent_popover = Gtk.Popover.new(self.recent_button)
        self.recent_popover.connect("show", self.on_recent_popover_show)
        self.recent_button.set_popover(self.recent_popover)
        self.workspace_bar.pack_start(self.recent_button, False, False, 0)

        self.workspace_name_label = self._single_line_label()
        self.workspace_name_label.get_style_context().add_class("workspace-status")
        self.workspace_bar.pack_start(self.workspace_name_label, True, True, 0)

        refresh_button = self._command_button("刷新", "view-refresh-symbolic", self.on_refresh)
        self.workspace_bar.pack_start(refresh_button, False, False, 0)

        self.git_account_button = self._command_button(
            "Git 账号", "avatar-default-symbolic", self.on_git_account
        )
        self.workspace_bar.pack_start(self.git_account_button, False, False, 0)

        settings_button = self._command_button(
            "设置", "preferences-system-symbolic", self.on_settings
        )
        self.workspace_bar.pack_start(settings_button, False, False, 0)

        self.advanced_button = Gtk.MenuButton(label="高级操作")
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label="高级整仓覆盖")
        item.set_tooltip_text("以一端为准覆盖所有分支和版本标签，包括回退和删除其他分支")
        item.connect("activate", self.on_advanced_sync)
        menu.append(item)
        self.publish_software_item = Gtk.MenuItem(label="发布软件到 GitHub")
        self.publish_software_item.connect("activate", self.on_publish_software)
        menu.append(self.publish_software_item)
        menu.show_all()
        self.advanced_button.set_popup(menu)
        self.workspace_bar.pack_start(self.advanced_button, False, False, 0)

    def _install_workspace_drop_target(self) -> None:
        target = Gtk.TargetEntry.new("text/uri-list", Gtk.TargetFlags.OTHER_APP, 0)
        self.drag_dest_set(Gtk.DestDefaults.ALL, [target], Gdk.DragAction.COPY)
        self.connect("drag-data-received", self.on_workspace_drop)

    @staticmethod
    def _single_line_label() -> Gtk.Label:
        label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        label.set_single_line_mode(True)
        label.set_width_chars(1)
        label.set_hexpand(True)
        return label

    def _icon_button(self, icon: str, tooltip: str, callback) -> Gtk.Button:
        button = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON)
        button.set_tooltip_text(tooltip)
        button.connect("clicked", callback)
        return button

    def _command_button(self, label: str, icon: str, callback) -> Gtk.Button:
        button = Gtk.Button(label=label)
        button.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        button.set_always_show_image(True)
        button.connect("clicked", callback)
        return button

    @staticmethod
    def _operation_summary(message: str) -> str:
        first = message.splitlines()[0] if message else "操作已完成"
        first = first.split("。", 1)[0].strip()
        if "已下载到" in first:
            first = first.split("已下载到", 1)[0] + "已下载"
        elif first.startswith("已从最近列表移除："):
            first = "已移除最近工作空间记录"
        return first[:64] + ("…" if len(first) > 64 else "")

    def _set_operation_status(
        self, message: str, summary: Optional[str] = None,
        level: str = "info", record: bool = True,
    ) -> None:
        summary = self._operation_summary(summary if summary is not None else message)
        self.status_label.set_text(summary)
        self.status_label.set_tooltip_text(message)
        context = self.status_label.get_style_context()
        for name in ("warning", "error"):
            context.remove_class(name)
        if level in ("warning", "error"):
            context.add_class(level)
        if record and message and self.workspace_path is not None:
            entries = self.operation_logs.setdefault(self.workspace_path, [])
            entry = OperationLogEntry(time.time(), summary, message, level)
            entries.append(entry)
            trimmed = len(entries) > OPERATION_LOG_LIMIT
            del entries[:-OPERATION_LOG_LIMIT]
            if (self.log_window is not None and self.workspace_path in self.operation_logs
                    and not self.log_window.get_modal()):
                if trimmed:
                    self._refresh_operation_log()
                else:
                    self._append_operation_log_entry(entry)

    def on_operation_log(self, _button) -> None:
        if self.workspace_path is None:
            return
        if self.log_window is None:
            window = Gtk.Window(title="操作日志", transient_for=self)
            window.set_default_size(940, 660)
            window.set_destroy_with_parent(True)
            window.get_style_context().add_class("version-manager-app")
            header = Gtk.HeaderBar(title="操作日志", show_close_button=True)
            header.get_style_context().add_class("app-header")
            window.set_titlebar(header)
            window.connect("destroy", self._operation_log_closed)
            self.log_window = window
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            window.add(root)
            self.log_workspace_label = self._single_line_label()
            self.log_workspace_label.set_margin_start(16)
            self.log_workspace_label.set_margin_end(16)
            self.log_workspace_label.set_margin_top(12)
            self.log_workspace_label.set_margin_bottom(12)
            root.pack_start(self.log_workspace_label, False, False, 0)
            self.log_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.log_scroll = scroll
            scroll.add(self.log_list)
            root.pack_start(scroll, True, True, 0)
            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            actions.get_style_context().add_class("footer")
            hint = self._single_line_label()
            hint.set_text("本次应用会话内保存，可选择并复制文字")
            hint.get_style_context().add_class("storage-status")
            actions.pack_start(hint, True, True, 0)
            self.copy_log_button = self._command_button("复制全部", "edit-copy-symbolic", self.on_copy_operation_log)
            actions.pack_start(self.copy_log_button, False, False, 0)
            close = Gtk.Button(label="关闭")
            close.connect("clicked", lambda _button: window.destroy())
            actions.pack_start(close, False, False, 0)
            root.pack_end(actions, False, False, 0)
        self._refresh_operation_log()
        self.log_window.show_all()
        self.log_window.present()

    def _operation_log_closed(self, _window) -> None:
        self.log_window = None

    def _refresh_operation_log(self) -> None:
        entries = self.operation_logs.get(self.workspace_path, [])
        self.log_workspace_label.set_text(f"{self.workspace_path} · {len(entries)} 条记录")
        self.log_workspace_label.set_tooltip_text(str(self.workspace_path))
        self.copy_log_button.set_sensitive(bool(entries))
        for child in self.log_list.get_children():
            child.destroy()
        self.empty_log_label = None
        if not entries:
            self.empty_log_label = Gtk.Label(label="当前工作空间暂无操作日志。")
            self.log_list.pack_start(self.empty_log_label, False, False, 0)
        for entry in reversed(entries):
            self._append_operation_log_entry(entry, prepend=False)
        self.log_list.show_all()

    def _append_operation_log_entry(
        self, entry: OperationLogEntry, prepend: bool = True,
    ) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.get_style_context().add_class("log-card")
        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title = self._single_line_label()
        title.set_text(entry.summary)
        title.set_tooltip_text(entry.summary)
        title.get_style_context().add_class("log-heading")
        title.get_style_context().add_class(entry.level)
        heading.pack_start(title, True, True, 0)
        timestamp = Gtk.Label(label=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.timestamp)))
        timestamp.get_style_context().add_class("storage-status")
        heading.pack_end(timestamp, False, False, 0)
        card.pack_start(heading, False, False, 0)
        details = Gtk.TextView(editable=False, wrap_mode=Gtk.WrapMode.CHAR)
        details.set_cursor_visible(False)
        details.get_buffer().set_text(entry.details)
        details.get_style_context().add_class("log-details")
        card.pack_start(details, False, False, 0)
        if prepend:
            if self.empty_log_label is not None:
                self.empty_log_label.destroy()
                self.empty_log_label = None
            self.log_list.pack_start(card, False, False, 0)
            self.log_list.reorder_child(card, 0)
            self.copy_log_button.set_sensitive(True)
            if hasattr(self, "log_scroll"):
                self.log_scroll.get_vadjustment().set_value(0)
            children = self.log_list.get_children()
            if len(children) > OPERATION_LOG_LIMIT:
                children[-1].destroy()
            card.show_all()
        else:
            self.log_list.pack_start(card, False, False, 0)
        return card

    def _operation_log_text(self) -> str:
        return "\n\n".join(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(entry.timestamp))}] "
            f"{entry.summary}\n{entry.details}"
            for entry in reversed(self.operation_logs.get(self.workspace_path, []))
        )

    def on_copy_operation_log(self, _button) -> None:
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(self._operation_log_text(), -1)

    def on_history_selection_changed(self, selection: Gtk.TreeSelection) -> None:
        if self.updating_history_selection:
            return
        _model, paths = selection.get_selected_rows()
        selected = [path.get_indices()[0] for path in paths]
        order = [index for index in self.history_selection_order if index in selected]
        order.extend(index for index in selected if index not in order)
        self.history_selection_order = order[-2:]
        self.updating_history_selection = True
        try:
            for index in order[:-2]:
                selection.unselect_path(Gtk.TreePath.new_from_indices([index]))
        finally:
            self.updating_history_selection = False
        self._update_history_actions()

    def _update_history_actions(self) -> None:
        count = len(self.selected_history())
        available = self.repository is not None and not self.busy
        self.compare_button.set_label("比较所选版本" if count == 2 else "所选版本与当前")
        self.compare_button.set_sensitive(available and count in (1, 2))
        self.compare_button.set_tooltip_text(
            "比较所选的两个版本" if count == 2 else "比较所选版本与当前工作空间；Ctrl 可选择两个版本"
        )
        self.selection_count_label.set_text(f"已选 {count} / 2")
        for button in (self.delete_button, self.export_button, self.edit_message_button):
            button.set_sensitive(available and count == 1)

    def on_compare_selected(self, button) -> None:
        if not self.repository or self.busy:
            return
        if len(self.selected_history()) == 1:
            self.on_compare_current(button)
        elif len(self.selected_history()) == 2:
            self.on_compare_versions(button)

    @staticmethod
    def _add_maximize_button(dialog: Gtk.Dialog) -> Gtk.Button:
        dialog.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        header = Gtk.HeaderBar()
        header.get_style_context().add_class("app-header")
        header.set_title(dialog.get_title())
        header.set_show_close_button(True)
        header.set_decoration_layout(":close")
        button = Gtk.Button.new_from_icon_name(
            "window-maximize-symbolic", Gtk.IconSize.BUTTON
        )
        button.set_tooltip_text("最大化窗口")
        button.connect(
            "clicked", VersionManagerWindow._on_toggle_dialog_maximized, dialog
        )
        dialog.connect(
            "window-state-event", VersionManagerWindow._on_dialog_window_state, button
        )
        header.pack_end(button)
        dialog.set_titlebar(header)
        return button

    @staticmethod
    def _on_toggle_dialog_maximized(_button, dialog: Gtk.Dialog) -> None:
        if dialog.is_maximized():
            dialog.unmaximize()
        else:
            dialog.maximize()

    @staticmethod
    def _on_dialog_window_state(_dialog, event, button: Gtk.Button) -> bool:
        maximized = bool(event.new_window_state & Gdk.WindowState.MAXIMIZED)
        icon = "window-restore-symbolic" if maximized else "window-maximize-symbolic"
        tooltip = "还原窗口" if maximized else "最大化窗口"
        button.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        button.set_tooltip_text(tooltip)
        return False

    def _build_content(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.get_style_context().add_class("app-shell")
        self.add(root)
        root.pack_start(self.workspace_bar, False, False, 0)

        self.info_bar = Gtk.InfoBar()
        self.info_bar.set_message_type(Gtk.MessageType.WARNING)
        self.info_label = Gtk.Label(xalign=0)
        self.info_label.set_use_markup(True)
        self.info_bar.get_content_area().add(self.info_label)
        self.info_action_button = self.info_bar.add_button("选择工作分支", Gtk.ResponseType.OK)
        self.info_bar.connect("response", self.on_return_main)
        root.pack_start(self.info_bar, False, False, 0)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.toolbar = toolbar
        toolbar.get_style_context().add_class("command-bar")
        self.save_button = self._command_button("发布版本", "document-save-symbolic", self.on_save_version)
        self.save_button.get_style_context().add_class("primary-action")
        self.save_button.set_tooltip_text("仅在本地创建版本，不上传到远程仓库")
        self.compare_button = self._command_button(
            "所选版本与当前", "edit-copy-symbolic", self.on_compare_selected
        )
        self.export_button = self._command_button("下载版本", "document-save-symbolic", self.on_download_version)
        self.edit_message_button = self._command_button(
            "修改说明", "document-edit-symbolic", self.on_edit_version_message
        )
        self.delete_button = self._command_button(
            "删除版本", "edit-delete-symbolic", self.on_delete_version
        )
        self.delete_button.get_style_context().add_class("destructive-action")
        self.changelog_button = self._command_button(
            "查看 CHANGELOG", "document-properties-symbolic", self.on_view_changelog
        )
        self.main_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.main_actions.get_style_context().add_class("command-bar")
        self.main_actions.pack_start(self.save_button, False, False, 0)
        separator = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        self.main_actions.pack_start(separator, False, False, 4)
        self.branch_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.branch_bar.pack_start(Gtk.Label(label="分支"), False, False, 0)
        self.branch_model = Gtk.ListStore(str, str, str, bool)
        self.branch_combo = Gtk.ComboBox.new_with_model(self.branch_model)
        self.branch_combo.set_id_column(0)
        branch_renderer = Gtk.CellRendererText()
        branch_renderer.set_property("ellipsize", 3)
        branch_renderer.set_property("max-width-chars", 24)
        self.branch_combo.pack_start(branch_renderer, True)
        self.branch_combo.add_attribute(branch_renderer, "text", 1)
        self.branch_combo.add_attribute(branch_renderer, "foreground", 2)
        self.branch_combo.add_attribute(branch_renderer, "foreground-set", 3)
        self.branch_combo.set_size_request(210, -1)
        self.branch_combo.connect("changed", self.on_branch_selected)
        self.branch_bar.pack_start(self.branch_combo, False, False, 0)
        self.new_branch_button = self._command_button("新建分支", "list-add-symbolic", self.on_create_branch)
        self.merge_button = self._command_button("合并到 main", "emblem-shared-symbolic", self.on_merge_to_main)
        self.delete_branch_button = self._command_button("删除分支", "edit-delete-symbolic", self.on_delete_branch)
        for button in (self.new_branch_button, self.merge_button, self.delete_branch_button):
            self.branch_bar.pack_start(button, False, False, 0)
        self.main_actions.pack_start(self.branch_bar, False, False, 0)
        self.remote_summary_label = self._single_line_label()
        self.remote_summary_label.get_style_context().add_class("remote-summary")
        self.main_actions.pack_start(self.remote_summary_label, True, True, 8)
        self.sync_local_button = self._command_button("覆盖本地", "go-down-symbolic", self.on_sync_local)
        self.sync_remote_button = self._command_button("覆盖远程", "go-up-symbolic", self.on_sync_remote)
        for button in (self.sync_local_button, self.sync_remote_button):
            button.get_style_context().add_class("sync-action")
            button.set_sensitive(False)
            self.main_actions.pack_start(button, False, False, 0)
        root.pack_start(self.main_actions, False, False, 0)

        self.merge_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                                 margin_start=16, margin_end=16, margin_top=8)
        self.merge_status_label = Gtk.Label(xalign=0)
        self.merge_status_label.set_line_wrap(True)
        self.merge_bar.pack_start(self.merge_status_label, False, False, 0)
        merge_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.complete_merge_button = Gtk.Button(label="完成合并")
        self.complete_merge_button.connect("clicked", self.on_complete_merge)
        self.abort_merge_button = Gtk.Button(label="取消合并")
        self.abort_merge_button.connect("clicked", self.on_abort_merge)
        merge_actions.pack_end(self.abort_merge_button, False, False, 0)
        merge_actions.pack_end(self.complete_merge_button, False, False, 0)
        self.merge_bar.pack_start(merge_actions, False, False, 0)
        root.pack_start(self.merge_bar, False, False, 0)

        self.notebook = Gtk.Notebook()
        history_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        filters = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                          margin_end=12)
        self.history_scope_combo = Gtk.ComboBoxText()
        self.history_scope_combo.append("current", "本分支相关版本")
        self.history_scope_combo.append("all", "全部分支版本")
        self.history_scope_combo.set_active_id("current")
        self.history_scope_combo.connect("changed", self.on_history_scope_changed)
        self.history_scope_combo.set_tooltip_text(
            "本分支相关版本包含当前分支版本和继承的正式版本；全部分支版本包含仓库内所有分支版本。"
        )
        for widget in (self.history_scope_combo, self.compare_button, self.delete_button,
                       self.export_button, self.edit_message_button, self.changelog_button):
            toolbar.pack_start(widget, False, False, 0)
        self.history_action_scroll = Gtk.ScrolledWindow()
        self.history_action_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.history_action_scroll.set_propagate_natural_height(True)
        self.history_action_scroll.add(toolbar)
        filters.pack_start(self.history_action_scroll, True, True, 0)
        self.selection_count_label = Gtk.Label(label="已选 0 / 2")
        self.selection_count_label.get_style_context().add_class("storage-status")
        self.selection_count_label.set_tooltip_text("Ctrl 多选或 Shift 范围选择；最多保留最近选中的两个版本")
        filters.pack_start(self.selection_count_label, False, False, 0)
        history_panel.pack_start(filters, False, False, 0)
        history_panel.pack_start(self._build_history_view(), True, True, 0)
        self.notebook.append_page(history_panel, Gtk.Label(label="版本历史"))
        self.notebook.append_page(self._build_changes_view(), Gtk.Label(label="当前修改"))
        root.pack_start(self.notebook, True, True, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        footer.get_style_context().add_class("footer")
        self.repo_label = self._single_line_label()
        self.repo_label.set_max_width_chars(32)
        self.repo_label.set_hexpand(False)
        self.repo_label.get_style_context().add_class("workspace-status")
        self.storage_label = Gtk.Label(xalign=1)
        self.storage_label.get_style_context().add_class("storage-status")
        self.storage_label.set_tooltip_text(
            "当前工作空间 Git 增量版本历史实际占用的磁盘空间，不包含工作空间源文件"
        )
        self.clear_recovery_button = Gtk.Button(label="清空恢复文件")
        self.clear_recovery_button.connect("clicked", self.on_clear_recovery_files)
        self.clear_recovery_button.set_sensitive(False)
        self.status_label = self._single_line_label()
        self.status_label.get_style_context().add_class("operation-status")
        self.footer = footer
        self.log_button = self._command_button("日志", "text-x-generic-symbolic", self.on_operation_log)
        footer.pack_start(self.repo_label, False, True, 0)
        footer.pack_start(self.status_label, True, True, 0)
        footer.pack_start(self.update_notice, False, False, 0)
        footer.pack_start(self.storage_label, False, False, 0)
        footer.pack_start(self.clear_recovery_button, False, False, 0)
        footer.pack_start(self.log_button, False, False, 0)
        root.pack_end(footer, False, False, 0)

    def _build_history_view(self) -> Gtk.Widget:
        self.history_store = Gtk.ListStore(str, str, str, str, str, str)
        self.history_tree = Gtk.TreeView(model=self.history_store)
        self.history_tree.set_headers_clickable(True)
        self.history_tree.get_style_context().add_class("data-table")
        self.history_tree.set_rules_hint(True)
        selection = self.history_tree.get_selection()
        selection.set_mode(Gtk.SelectionMode.MULTIPLE)
        selection.connect("changed", self.on_history_selection_changed)
        self.history_tree.connect("row-activated", self._on_history_row_activated)
        self.history_tree.connect("button-press-event", self.on_history_button_press)
        self.history_tree.connect("key-press-event", self.on_history_key_press)
        self.history_tree.set_has_tooltip(True)
        self.history_tree.connect("query-tooltip", self._history_remark_tooltip)
        columns = (
            ("版本", 0, 150),
            ("日期", 1, 110),
            ("修改说明", 2, 520),
            ("提交", 3, 100),
        )
        self.history_compare_columns: List[Gtk.TreeViewColumn] = []
        for title, index, width in columns:
            renderer = Gtk.CellRendererText()
            renderer.set_property("ellipsize", 3)
            column = Gtk.TreeViewColumn(title, renderer, text=index)
            column.set_min_width(width)
            column.set_resizable(True)
            self.history_tree.append_column(column)
            if index == 0:
                self.version_column = column
            else:
                self.history_compare_columns.append(column)
        renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
        self.remark_column = Gtk.TreeViewColumn("备注", renderer, text=5)
        self.remark_column.set_min_width(180)
        self.remark_column.set_resizable(True)
        self.remark_column.set_expand(True)
        self.history_tree.append_column(self.remark_column)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.history_tree)
        return scroll

    def _on_history_row_activated(self, tree, path, column) -> None:
        event = Gtk.get_current_event()
        if (column in self.history_compare_columns and event is not None
                and event.type in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.DOUBLE_BUTTON_PRESS)):
            # Mouse comparison is dispatched below; GTK's gesture controller can
            # also emit this signal before the legacy button-press handler runs.
            return
        self.on_history_activated(tree, path, column)

    def on_history_key_press(self, tree, event) -> bool:
        self.history_click = None
        if event.keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        if event.state & Gtk.accelerator_get_default_mod_mask():
            return False
        path, column = tree.get_cursor()
        if path is not None and self.selected_history():
            self.on_history_activated(tree, path, column or self.version_column)
        # Consume Enter so GTK cannot also activate the row or change its selection.
        return True

    def on_history_button_press(self, tree, event) -> bool:
        if event.type not in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.DOUBLE_BUTTON_PRESS):
            return False
        previous = self.history_click
        self.history_click = None
        if (event.button != 1 or event.window != tree.get_bin_window()
                or event.state & Gtk.accelerator_get_default_mod_mask()
                or not self.repository or self.busy):
            return False
        row = tree.get_path_at_pos(int(event.x), int(event.y))
        if row is None:
            return False
        path, column = row[:2]
        indices = path.get_indices()
        if column not in self.history_compare_columns or not indices:
            return False
        index = indices[0]
        if not 0 <= index < len(self.history_entries):
            return False
        if event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
            # The second ordinary press already dispatched the double click.
            return True
        entry = self.history_entries[index]
        settings = tree.get_settings()
        if (previous is not None and previous.repository is self.repository
                and previous.entry == entry and previous.column is column
                and ((event.time - previous.time) & 0xffffffff) <= settings.get_property("gtk-double-click-time")
                and abs(event.x - previous.x) <= settings.get_property("gtk-double-click-distance")
                and abs(event.y - previous.y) <= settings.get_property("gtk-double-click-distance")
                and all(item in self.history_entries for item in previous.selected)):
            if previous.selected:
                selection = tree.get_selection()
                selection.unselect_all()
                for item in previous.selected:
                    selection.select_path(Gtk.TreePath.new_from_indices([self.history_entries.index(item)]))
            self.on_history_activated(tree, path, column)
            return True
        selected = self.selected_history()
        # GTK collapses a multiple selection on the first unmodified click.
        # Keep its original order only when clicking one of the two selected rows.
        pair = tuple(self.history_entries[item] for item in self.history_selection_order) \
            if len(selected) == 2 and entry in selected else ()
        self.history_click = _HistoryClickSnapshot(
            self.repository, entry, column, pair, event.time, event.x, event.y,
        )
        # Match an ordinary unmodified click while keeping GTK's separate click
        # counter out of comparison dispatch. Ctrl/Shift clicks remain native.
        tree.grab_focus()
        tree.set_cursor(path, column, False)
        return True

    def _history_remark_tooltip(self, tree, x, y, keyboard, tooltip) -> bool:
        if keyboard:
            path, column = tree.get_cursor()
        else:
            coordinates = tree.convert_widget_to_bin_window_coords(x, y)
            row = tree.get_path_at_pos(*coordinates)
            if row is None:
                return False
            path, column = row[:2]
        if path is None or column != self.remark_column:
            return False
        index = path.get_indices()[0]
        if index >= len(self.history_entries):
            return False
        entry = self.history_entries[index]
        tooltip.set_text(entry.remark or ("双击编辑备注" if not entry.read_only else "此版本备注只读"))
        tree.set_tooltip_cell(tooltip, path, column, None)
        return True

    def _build_changes_view(self) -> Gtk.Widget:
        self.change_store = Gtk.ListStore(str, str)
        tree = Gtk.TreeView(model=self.change_store)
        tree.get_style_context().add_class("data-table")
        tree.set_rules_hint(True)
        status_renderer = Gtk.CellRendererText()
        path_renderer = Gtk.CellRendererText()
        tree.append_column(Gtk.TreeViewColumn("状态", status_renderer, text=0))
        path_column = Gtk.TreeViewColumn("文件", path_renderer, text=1)
        path_column.set_expand(True)
        tree.append_column(path_column)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(tree)
        return scroll

    def _apply_style(self) -> None:
        screen = self.get_screen()
        if screen in self._style_providers:
            return
        css = b"""
        window.version-manager-app { background-color: #f3f6f8; color: #24313b; }
        headerbar.app-header, headerbar.app-header:backdrop {
            min-height: 48px; padding: 4px 10px; background-image: none;
            background-color: #ffffff; border-bottom: 1px solid #d9e0e5;
            color: #24313b; box-shadow: none; text-shadow: none;
        }
        headerbar.app-header .title, headerbar.app-header .subtitle {
            color: #24313b; text-shadow: none;
        }
        headerbar.app-header button {
            min-height: 28px; min-width: 24px; padding: 4px 8px;
            background-image: none; background-color: #ffffff; color: #26343e;
            border: 1px solid #d4dce2; border-radius: 4px;
            box-shadow: none; text-shadow: none;
        }
        headerbar.app-header button label, headerbar.app-header button image {
            color: inherit; -gtk-icon-shadow: none;
        }
        headerbar.app-header button:hover {
            background-color: #edf3f5; border-color: #9eafb9;
        }
        headerbar.app-header button:disabled {
            color: #89959d; background-color: #f3f5f6;
        }
        .command-bar button.sync-action {
            padding: 3px 8px; font-weight: bold;
        }
        headerbar.app-header button.titlebutton.close:hover {
            background-color: #bb3030; border-color: #982727; color: white;
        }
        .command-bar {
            padding: 9px 12px; background-color: #f8fafb;
            border-bottom: 1px solid #d9e0e5;
        }
        .workspace-bar {
            padding: 8px 12px; background-color: #ffffff;
            border-bottom: 1px solid #d9e0e5;
        }
        .command-bar button, .workspace-bar button {
            min-height: 28px; padding: 3px 8px; border-radius: 4px;
            border: 1px solid #d4dce2; background-image: none;
            background-color: #ffffff; color: #26343e;
        }
        .command-bar button label, .command-bar button image,
        .workspace-bar button label, .workspace-bar button image {
            color: inherit; -gtk-icon-shadow: none;
        }
        .command-bar button:hover { background-color: #edf3f5; border-color: #9eafb9; }
        .command-bar button:disabled { color: #89959d; background-color: #f3f5f6; }
        .command-bar button.primary-action,
        .command-bar button.primary-action:disabled {
            color: #ffffff; background-color: #197d87; border-color: #126a73;
            text-shadow: none; opacity: 1;
        }
        .command-bar button.primary-action:hover { background-color: #126d76; }
        .command-bar button.destructive-action { color: #a73232; }
        .command-bar button.destructive-action:hover {
            color: #8f2222; background-color: #fff0ef; border-color: #d99a96;
        }
        .command-separator { margin: 3px 3px; background-color: #d5dde2; }
        notebook { padding: 8px 12px 10px; }
        notebook > header { background-color: transparent; border-bottom: 1px solid #d5dde2; }
        notebook > header > tabs > tab { padding: 8px 14px; color: #5d6a73; }
        notebook > header > tabs > tab:checked {
            color: #126d76; border-bottom: 2px solid #197d87;
        }
        treeview.data-table.view {
            padding: 2px; background-color: #ffffff; color: #26343e;
            border: 1px solid #d9e0e5;
        }
        treeview.data-table.view:selected,
        treeview.data-table.view:selected:focus {
            background-color: #d9eff0; color: #17383b;
        }
        treeview.data-table header button {
            min-height: 32px; padding: 4px 8px; color: #43525c;
            background-image: none; background-color: #edf2f4;
            border: 0; border-right: 1px solid #d9e0e5;
            border-bottom: 1px solid #d9e0e5; border-radius: 0;
            font-weight: bold;
        }
        .footer {
            min-height: 34px; padding: 6px 12px; background-color: #ffffff;
            border-top: 1px solid #d9e0e5;
        }
        .workspace-status { color: #43525c; }
        .storage-status { color: #687780; }
        .operation-status { color: #126d76; font-weight: bold; }
        .operation-status.warning, .log-heading.warning { color: #936110; }
        .operation-status.error, .log-heading.error { color: #a73232; }
        .log-heading { color: #126d76; font-weight: bold; }
        .log-card {
            padding: 12px 14px; background-color: #ffffff;
            border: 1px solid #d9e0e5; border-radius: 6px;
        }
        textview.log-details, textview.log-details text {
            background-color: #ffffff; color: #43525c;
        }
        .remote-summary { color: #43525c; }
        .remote-summary.synced { color: #32804f; }
        .remote-summary.pending { color: #a73232; }
        .sync-summary {
            padding: 12px; border: 1px solid #cbdde0; border-radius: 6px;
            background-color: #eaf4f5; color: #234a50;
        }
        .sync-comparison {
            padding: 14px; border-bottom: 1px solid #d9e0e5;
            background-color: #ffffff;
        }
        .sync-heading { font-weight: bold; }
        .sync-effect { color: #a73232; font-weight: bold; }
        .sync-note { color: #687780; }
        .dialog-title { color: #24343e; font-size: 14pt; font-weight: bold; }
        dialog { background-color: #f3f6f8; color: #26343e; }
        dialog entry, dialog spinbutton, dialog combobox button {
            min-height: 30px; padding: 3px 7px; border-radius: 4px;
            background-color: #ffffff; color: #26343e;
            border: 1px solid #cbd5db;
        }
        dialog entry:focus, dialog spinbutton:focus, dialog combobox button:focus {
            border-color: #197d87;
        }
        dialog button { min-height: 30px; padding: 3px 10px; border-radius: 4px; }
        dialog scrolledwindow { border: 1px solid #d9e0e5; }
        infobar.warning { background-color: #fff3dc; color: #654d1b; }
        .command-bar button.sync-pending,
        .command-bar button.sync-pending:disabled,
        dialog button.sync-pending,
        dialog button.sync-pending:disabled {
            background-image: none; background-color: #bb3030; color: white;
            border-color: #982727; text-shadow: none; box-shadow: none; opacity: 1;
        }
        .command-bar button.sync-pending:hover,
        dialog button.sync-pending:hover { background-color: #a32929; }
        .command-bar button.sync-synced,
        .command-bar button.sync-synced:disabled,
        dialog button.sync-synced,
        dialog button.sync-synced:disabled {
            background-image: none; background-color: #32804f; color: white;
            border-color: #286b41; text-shadow: none; box-shadow: none; opacity: 1;
        }
        .command-bar button.sync-unavailable,
        .command-bar button.sync-unavailable:disabled,
        dialog button.sync-unavailable,
        dialog button.sync-unavailable:disabled {
            background-image: none; background-color: #f1f4f5; color: #89959d;
            border-color: #d5dde2; text-shadow: none; box-shadow: none; opacity: 1;
        }
        dialog button.sync-pending label,
        dialog button.sync-synced label,
        dialog button.sync-unavailable label {
            color: inherit; text-shadow: none;
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self._style_providers[screen] = provider

    def on_new_window(self, _button) -> None:
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            application.activate_action("new-window", None)

    def _application_installing(self) -> bool:
        application = self.get_application()
        return isinstance(application, VersionManagerApplication) and application.installing

    def load_workspace(self, path: Path) -> bool:
        if self.busy or self._application_installing():
            return False
        if not self.workspace_loaded:
            self.workspace_path = None
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError) as error:
            self.show_error(str(error))
            return False
        if not resolved.is_dir():
            self.show_error("所选工作空间不存在。")
            return False
        try:
            repository = GitRepository(resolved)
            common = (resolved / repository.run(["rev-parse", "--git-common-dir"]).strip()).resolve()
        except NotGitRepositoryError:
            repository, common = None, None
            if (resolved / ".git").exists() or (resolved / ".git").is_symlink():
                self.show_error("所选目录的 Git 元数据无效，请先修复后再打开。")
                return False
        except (GitError, OSError) as error:
            self.show_error(str(error))
            return False
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            try:
                owner = application.find_workspace_window(resolved, common, exclude=self)
            except (GitError, OSError) as error:
                self.show_error(str(error))
                return False
            if owner is not None:
                owner.present()
                if owner.workspace_path != resolved:
                    self.show_error("同一 Git 仓库的另一个工作树已在窗口中打开，请先关闭该窗口。")
                    owner.present()
                    return False
                return True
        self.history_click = None
        self.background_generation += 1
        self.workspace_path = resolved
        self.workspace_common_directory = common
        self.workspace_loaded = True
        self.repository = repository
        self.remote_sync_error = None
        self.branch_generation += 1
        self.remote_branch_choices = []
        self.remote_branch_url = ""
        self._invalidate_remote_status()
        self.updating_history_scope = True
        self.history_scope_combo.set_active_id("current")
        self.updating_history_scope = False
        history_error = ""
        try:
            self._save_repository_path(self.workspace_path)
        except (OSError, configparser.Error, GitError) as error:
            history_error = f"工作空间已打开，但最近记录保存失败：{error}"
        self.workspace_name_label.set_text(self.workspace_path.name)
        self.workspace_name_label.set_tooltip_text(str(self.workspace_path))
        if self.log_window is not None:
            self._refresh_operation_log()
        self.refresh()

        if history_error:
            self.show_error(history_error)
        return True

    def _invalidate_requests(self) -> None:
        self.history_click = None
        self.background_alive = False
        self.background_generation += 1
        if self.background_timer is not None:
            GLib.source_remove(self.background_timer)
            self.background_timer = None
        self.branch_generation += 1
        self._invalidate_remote_status()
        if self.log_window is not None:
            self.log_window.destroy()

    def _refresh_branch_choices(self) -> None:
        self.updating_branch_choices = True
        try:
            self.branch_choices = {}
            self.branch_model.clear()
            if not self.repository:
                self.branch_model.append(["none", "未启用版本管理", None, False])
                self.branch_combo.set_active_id("none")
                self.branch_bar.set_sensitive(False)
                self.branch_bar.set_tooltip_text("请先发布首个版本")
                self.merge_bar.hide()
                self.merge_bar.set_no_show_all(True)
                return
            repo = self.repository
            try:
                remote_url = repo._sync_target()
            except GitError:
                remote_url = ""
            if self.remote_branch_url != remote_url:
                self.remote_branch_choices = []
                self.remote_branch_url = remote_url
                self.branch_generation += 1
            branches = repo.local_branches()
            active = "detached"
            if not repo.current_branch():
                self.branch_model.append([active, "历史提交（请选择分支）", None, False])
            for choice in combine_branch_choices(branches, self.remote_branch_choices):
                key = "branch:" + choice.name
                self.branch_choices[key] = choice
                self.branch_model.append([
                    key, choice.label, choice.foreground, choice.foreground is not None,
                ])
                if choice.current:
                    active = key
            self.branch_combo.set_active_id(active)
            self.branch_combo.set_tooltip_text("当前分支：" + (repo.current_branch() or "历史提交"))
            state = repo.merge_state()
            self.branch_bar.set_sensitive(not self.busy and not state.active)
            has_head = bool(repo.run(["rev-parse", "--verify", "HEAD"], check=False).strip())
            self.new_branch_button.set_sensitive(has_head and repo.current_branch() == "main")
            self.merge_button.set_sensitive(any(branch.name == "main" for branch in branches) and len(branches) > 1)
            self.delete_branch_button.set_sensitive(any(
                branch.name != "main" for branch in [*branches, *self.remote_branch_choices]
            ))
            self.branch_bar.set_tooltip_text("main 发正式版；开发分支发自己的预发布版")
            self._refresh_merge_controls(state)
        finally:
            self.updating_branch_choices = False

    def _refresh_merge_controls(self, state: MergeState) -> None:
        self.merge_bar.set_no_show_all(not state.active)
        if not state.active:
            self.merge_bar.hide()
            return
        message = f"正在手动合并 {state.source or '开发分支'} → main。"
        if state.tool_closed:
            message += "对比工具已关闭，请完成合并或取消。"
        else:
            message += "请在对比工具内逐项同步，保存后关闭工具。"
        message += "完成前禁止切换、发布和同步。"
        if state.notice:
            message += "\n" + state.notice
        self.merge_status_label.set_text(message)
        self.complete_merge_button.set_no_show_all(not state.tool_closed)
        self.abort_merge_button.set_no_show_all(not state.tool_closed)
        self.complete_merge_button.set_visible(state.tool_closed)
        self.abort_merge_button.set_visible(state.tool_closed)
        self.complete_merge_button.set_sensitive(state.ready and not self.busy)
        self.abort_merge_button.set_sensitive(not self.busy)
        self.merge_bar.show_all()

    def on_branch_selected(self, combo) -> None:
        if self.updating_branch_choices or self.busy or not self.repository:
            return
        branch = self.branch_choices.get(combo.get_active_id())
        if not branch or branch.current:
            return
        repo = self.repository
        self._refresh_branch_choices()
        self.run_background(
            f"正在切换到 {branch.name}…",
            lambda: repo.switch_branch(branch.name, branch.source, branch.oid), "分支已切换。",
        )

    def on_create_branch(self, _button) -> None:
        if not self.repository or self.busy:
            return
        repo = self.repository
        try:
            releases = repo.formal_releases()
            if not releases:
                raise GitError("请先在 main 发布正式版本，再从该版本创建开发分支。")
        except GitError as error:
            self.show_error(str(error))
            return
        dialog = Gtk.Dialog(title="从 main 正式版本新建分支", transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "创建并切换", Gtk.ResponseType.OK)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=16)
        content.pack_start(Gtk.Label(label="选择固定正式版基线；开发分支只递增自己的 beta 序号。", wrap=True), False, False, 0)
        base_combo = Gtk.ComboBoxText()
        for tag in releases:
            base_combo.append(tag.name, f"{tag.name} · {tag.commit[:12]}")
        base_combo.set_active(0)
        selected = self.selected_history()
        if len(selected) == 1 and selected[0].tags:
            tag = selected[0].tags[0]
            if any(release.name == tag for release in releases):
                base_combo.set_active_id(tag)
        content.pack_start(base_combo, False, False, 0)
        entry = Gtk.Entry(placeholder_text="新分支名称，例如 branch1、feature/camera")
        content.pack_start(entry, False, False, 0)
        dialog.get_content_area().add(content)
        dialog.show_all()
        response = dialog.run()
        name, base = entry.get_text().strip(), base_combo.get_active_id()
        dialog.destroy()
        if response == Gtk.ResponseType.OK:
            self.run_background("正在从正式版本创建分支…", lambda: repo.create_branch(name, base), "分支已创建。")

    def _choose_development_branch(self, title: str, include_remote: bool = False) -> Optional[str]:
        dialog = Gtk.Dialog(title=title, transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "继续", Gtk.ResponseType.OK)
        combo = Gtk.ComboBoxText(margin=16)
        for choice in combine_branch_choices(
            self.repository.local_branches(), self.remote_branch_choices if include_remote else [],
        ):
            if choice.name != "main":
                combo.append(choice.name, choice.label if include_remote else choice.name)
        combo.set_active(0)
        if self.repository.current_branch() != "main":
            combo.set_active_id(self.repository.current_branch())
        dialog.get_content_area().add(combo)
        dialog.show_all()
        response = dialog.run()
        branch = combo.get_active_id()
        dialog.destroy()
        return branch if response == Gtk.ResponseType.OK else None

    def on_merge_to_main(self, _button) -> None:
        if not self.repository or self.busy:
            return
        source = self._choose_development_branch("选择最新 beta 合并到 main")
        if source:
            repo = self.repository
            self.run_background("正在检查本地合并版本…", lambda: repo.plan_merge(source),
                                "合并清单已就绪。", merge_preview=True)

    def _background_merge_ready(self, plan: BranchMergePlan) -> bool:
        repository = self.repository
        generation = self.background_generation
        self._end_background()
        self.refresh()
        if not self.repository:
            return False
        dialog = Gtk.MessageDialog(transient_for=self, modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.OK_CANCEL, text="打开手动合并目录对比？")
        dialog.format_secondary_text(
            f"来源：{display_version(plan.source_tag)}\n提交：{plan.source_oid}\n\n"
            f"目标：main / {plan.target_version}\n提交：{plan.target_oid}\n\n"
            "左侧为来源只读副本，右侧为 main 编辑副本，请逐项同步后保存并关闭工具。\n"
            "任一侧 .gitignore 忽略的路径均隐藏且不写回。完成时保存 main 普通提交，"
            "不发布、不创建标签；完成后刷新 main 的本地版本文件。"
        )
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        response = dialog.run()
        dialog.destroy()
        if (not self.background_alive or repository is not self.repository
                or generation != self.background_generation):
            return False
        if response == Gtk.ResponseType.OK:
            repo = repository
            self.run_background(
                "正在准备手动合并目录…", lambda: repo.merge_to_main(plan.source, expected=plan),
                "对比副本已就绪。", result_callback=self._background_comparison_prepared,
            )
        return False

    def _background_comparison_prepared(self, session: MergeComparisonSession) -> bool:
        self._end_background()
        self.refresh()
        repo = self.repository
        if repo and repo.merge_state().active:
            self.run_background(
                "请在对比工具中逐项同步，保存并关闭工具…",
                lambda: repo.launch_merge_comparison(session), "对比工具已关闭。",
                result_callback=self._background_comparison_ready,
            )
        return False

    def _background_comparison_ready(self, result: MergeComparisonResult) -> bool:
        self._end_background()
        self.refresh()
        self._set_operation_status(f"对比工具已关闭，共 {len(result.changes)} 项文件变更；请选择完成合并或取消合并。")
        return False

    def on_complete_merge(self, _button) -> None:
        if not self.repository or self.busy:
            return
        repo = self.repository
        def preview():
            record = repo._merge_review_record()
            session = MergeComparisonSession(record["comparison_session"], display_version(record["source_tag"]))
            return repo.merge_comparison_result(session)
        self.run_background("正在检查手动合并结果…", preview, "合并结果已就绪。",
                            result_callback=self._confirm_complete_merge)

    def _confirm_complete_merge(self, result: MergeComparisonResult) -> bool:
        repository = self.repository
        generation = self.background_generation
        self._end_background()
        self.refresh()
        if not self.repository:
            return False
        dialog = Gtk.Dialog(title="完成合并", transient_for=self, modal=True)
        dialog.add_buttons("返回", Gtk.ResponseType.CANCEL, "完成合并", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.set_default_size(740, 480)
        content = dialog.get_content_area()
        content.pack_start(Gtk.Label(
            label="将以下手动选择的结果保存为 main 普通提交；保留 VERSION，不发布或创建标签。",
            xalign=0, wrap=True, margin=12,
        ), False, False, 0)
        view = Gtk.TextView(editable=False, monospace=True)
        view.get_buffer().set_text("\n".join(f"{action} · {path}" for path, action in result.changes)
                                   or "没有文件变化；完成后创建 main 普通提交以记录此次确认。")
        scroll = Gtk.ScrolledWindow()
        scroll.add(view)
        content.pack_start(scroll, True, True, 12)
        cleanup = Gtk.CheckButton(label="删除来源分支及其全部 beta 标签（仅本地）", margin=12)
        cleanup.set_active(True)
        content.pack_start(cleanup, False, False, 0)
        dialog.show_all()
        response = dialog.run()
        delete_source = cleanup.get_active()
        dialog.destroy()
        if (not self.background_alive or repository is not self.repository
                or generation != self.background_generation):
            return False
        if response == Gtk.ResponseType.OK:
            repo = repository
            self.run_background("正在保存 main 并完成合并…",
                                lambda: repo.complete_merge(delete_source=delete_source), "合并已完成。")
        return False

    def on_abort_merge(self, _button) -> None:
        if self.repository and not self.busy:
            self.run_background("正在取消手动合并…", self.repository.abort_merge, "合并已取消。")

    def on_delete_branch(self, _button) -> None:
        if not self.repository or self.busy:
            return
        name = self._choose_development_branch("删除本地或 origin 分支", include_remote=True)
        if name:
            repo = self.repository
            self.run_background(
                "正在检查分支和远程状态…", lambda: repo.preview_branch_deletion(name), "",
                result_callback=lambda preview: self._background_branch_deletion_ready(repo, preview),
            )

    def _background_branch_deletion_ready(self, repository: GitRepository, preview: BranchDeletionPreview) -> bool:
        self._end_background()
        if repository is not self.repository:
            return False
        name = preview.name
        dialog = Gtk.Dialog(title=f"删除分支 {name}", transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "删除", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
        description = (f"删除本地 {name} 及其全部 beta 标签。" if preview.local is not None
                       else f"删除 origin/{name} 及其全部 beta 标签；本地没有此分支。")
        content.pack_start(Gtk.Label(label=description, wrap=True, xalign=0), False, False, 0)
        remote_check = Gtk.CheckButton(label="同时删除 origin 同名分支及其全部 beta 标签")
        remote_check.set_active(False)
        if preview.local is not None and preview.remote is not None:
            content.pack_start(remote_check, False, False, 0)
            content.pack_start(Gtk.Label(
                label="远程删除超时仍会删除本地；远程结果需恢复连接后刷新核对。",
                wrap=True, xalign=0,
            ), False, False, 0)
        if preview.remote is not None:
            content.pack_start(Gtk.Label(
                label=f"远程将删除 1 个分支及 {len(preview.remote.refs) - 1} 个 beta 标签；旧引用会保存在本机恢复点。",
                wrap=True, xalign=0,
            ), False, False, 0)
        elif preview.remote_error:
            content.pack_start(Gtk.Label(
                label="未确认可删除的远程分支，本次只能删除本地。\n" + preview.remote_error,
                wrap=True, xalign=0,
            ), False, False, 0)
        dialog.get_content_area().add(content)
        dialog.show_all()
        response = dialog.run()
        delete_remote = preview.local is None or remote_check.get_active()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            self.refresh()
            return False
        if preview.local is None:
            operation = lambda: repository.delete_remote_branch(name, preview.remote)
        elif delete_remote:
            operation = lambda: repository.delete_branch_with_remote(name, preview.local, preview.remote)
        else:
            operation = lambda: repository.delete_branch(name, expected=preview.local)
        self.run_background("正在删除分支及 beta 标签…", operation, "分支已删除。", remote_sync=delete_remote)
        return False

    def on_history_scope_changed(self, _combo) -> None:
        if not self.updating_history_scope and not self.busy:
            self.refresh(update_remote=False)

    def refresh(self, check_remote: bool = True, update_remote: bool = True) -> None:
        has_workspace = self.workspace_path is not None
        title = f"{APP_NAME} · {self.workspace_path.name if has_workspace else '新窗口'}"
        self.set_title(title)
        self.header.props.title = title
        self.workspace_name_label.set_text(self.workspace_path.name if has_workspace else "未打开工作空间")
        self.workspace_name_label.set_tooltip_text(str(self.workspace_path) if has_workspace else "打开或选择最近工作空间")
        for widget in (self.git_account_button, self.advanced_button, self.log_button,
                       self.main_actions, self.toolbar, self.notebook):
            widget.set_sensitive(has_workspace and not self._application_installing())
        self._refresh_recovery_cleanup_button()
        self.history_click = None
        self.history_selection_order = []
        self.history_tree.get_selection().unselect_all()
        if not self.repository:
            self._refresh_branch_choices()
            self.history_entries = []
            self.history_store.clear()
            self.change_store.clear()
            self.info_mode = "unversioned" if has_workspace else "empty"
            self.info_label.set_markup(
                "<b>该工作空间还没有版本</b>  启用后可选择文件并保存第一个版本。" if has_workspace else
                "<b>欢迎使用工作空间版本管理</b>  打开文件夹，或从“最近工作空间”选择目录。"
            )
            self.info_action_button.set_label("启用版本管理" if has_workspace else "打开工作空间")
            self.info_bar.show_all()
            self.save_button.set_sensitive(False)
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("unavailable", "请先启用版本管理并发布本地版本。"))
            self.compare_button.set_sensitive(False)
            self.export_button.set_sensitive(False)
            self.edit_message_button.set_sensitive(False)
            self.delete_button.set_sensitive(False)
            self.changelog_button.set_sensitive(False)
            self.repo_label.set_text(f"{self.workspace_path}  ·  未启用版本管理" if has_workspace else "未打开工作空间")
            self.repo_label.set_tooltip_text(str(self.workspace_path) if has_workspace else "")
            self.storage_label.set_text("版本存储 0 B")
            self._set_operation_status("尚无版本" if has_workspace else "请选择工作空间", record=False)
            self._update_history_actions()
            return
        try:
            self._refresh_branch_choices()
            changes = self.repository.status()
            self.history_entries = self.repository.history(all_versions=self.history_scope_combo.get_active_id() == "all")
            self.history_store.clear()
            for entry in self.history_entries:
                version = ", ".join(display_version(tag) for tag in entry.tags)
                self.history_store.append(
                    [version, entry.date, entry.subject, entry.short_commit, entry.commit,
                     " ".join(entry.remark.splitlines())]
                )
            self.change_store.clear()
            for change in changes:
                self.change_store.append([change.status, change.path])

            branch = self.repository.current_branch()
            if branch:
                self.repository.remember_working_branch()
                self.info_mode = ""
                self.info_bar.hide()
                self.save_button.set_sensitive(not self.repository.merge_state().active)
                self.save_button.set_label("发布正式版本" if branch == "main" else "发布预发布版本")
                self.save_button.set_tooltip_text(
                    "创建全仓库正式标签，例如 v0.3.1"
                    if branch == "main" else f"创建仅属于 {branch} 的预发布标签，例如 {branch}/v0.3.0-beta.0.0.1"
                )
                branch_label = branch
            else:
                self.info_mode = "detached"
                label = html.escape(self.repository.head_label())
                self.info_label.set_markup(
                    f"<b>当前正在查看历史版本 {label}</b>  发布版本已禁用，请返回工作分支或新建分支。"
                )
                previous = self.repository.last_working_branch()
                self.info_action_button.set_label(f"返回 {previous}" if previous else "选择工作分支")
                self.info_bar.show_all()
                self.save_button.set_sensitive(False)
                branch_label = f"历史版本 {self.repository.head_label()}"
            self.repo_label.set_text(f"{self.repository.path}  ·  {branch_label}")
            self.repo_label.set_tooltip_text(f"{self.repository.path}  ·  {branch_label}")
            self.storage_label.set_text(
                f"版本存储 {format_storage_size(self.repository.storage_size())}"
            )
            status = "工作区干净" if not changes else f"{len(changes)} 项修改"
            self._set_operation_status(status, record=False)
            self._update_history_actions()
            self.changelog_button.set_sensitive(True)
            if not update_remote:
                return
            if check_remote:
                self._refresh_remote_status()
            else:
                self._invalidate_remote_status()
                self._set_remote_status(RemoteSyncStatus(
                    "unavailable", "配置已保存，尚未验证远程状态。请点击“刷新”或“保存并验证连接”。",
                ))
        except GitError as error:
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("unavailable", str(error)))
            self.show_error(str(error))

    def _invalidate_remote_status(self) -> None:
        self.remote_status_generation += 1
        self.remote_status_snapshot = None

    def _set_remote_status(self, status: RemoteSyncStatus) -> None:
        self.remote_status = status
        if status.state == "unavailable":
            self.remote_branch_choices = []
            self._refresh_branch_choices()
        elif status.state in ("pending", "synced") and status.snapshot is not None:
            self.remote_branch_url = status.snapshot.remote_url
            self.remote_branch_choices = sorted([
                BranchInfo(ref[len("refs/heads/"):], "remote", oid)
                for ref, oid in status.remote_refs if ref.startswith("refs/heads/")
            ], key=lambda branch: branch.name)
            self._refresh_branch_choices()
        has_differences = bool(status.local_changes or status.remote_changes or status.state == "pending")
        self.remote_summary_label.set_text({
            "synced": "与远程一致", "pending": "当前分支有差异",
            "checking": "正在检查远程…", "unavailable": "检查远程失败",
        }.get(status.state, "尚未检查远程"))
        tooltip = status.message
        if has_differences and status.local_changes:
            tooltip += "\n\n以远程为准：\n" + (status.local_message or "当前操作暂不可用。")
        if has_differences and status.remote_changes:
            tooltip += "\n\n以本地为准：\n" + (status.remote_message or "当前操作暂不可用。")
        self.remote_summary_label.set_tooltip_text(tooltip)
        context = self.remote_summary_label.get_style_context()
        for state in ("synced", "pending", "checking", "unavailable"):
            context.remove_class(state)
        context.add_class(status.state)
        pending = has_differences
        self._set_sync_button(
            self.sync_local_button,
            status.can_sync_local,
            pending,
            status.message + "\n" + (status.local_message or "以远程为准覆盖本地，仅作用于当前分支及所属版本标签、备注，包括回退和删除；其他分支不受影响。"),
            status.local_message or status.message,
        )
        self.sync_local_button.set_tooltip_text(
            "以远程为准覆盖本地，仅作用于当前分支及所属版本标签、备注，包括回退和删除；其他分支不受影响。\n" +
            (status.local_message or status.message)
        )
        self._set_sync_button(
            self.sync_remote_button,
            status.can_sync_remote,
            pending,
            status.message + "\n" + (status.remote_message or "以本地为准覆盖远程，仅作用于当前分支及所属版本标签、备注，包括回退和删除；其他分支不受影响。"),
            status.remote_message or status.message,
        )
        self.sync_remote_button.set_tooltip_text(
            "以本地为准覆盖远程，仅作用于当前分支及所属版本标签、备注，包括回退和删除；其他分支不受影响。\n" +
            (status.remote_message or status.message)
        )

    def _set_sync_button(
        self, button: Gtk.Button, can_sync: bool, pending: bool,
        active_message: str, inactive_message: str,
    ) -> None:
        context = button.get_style_context()
        context.remove_class("sync-synced")
        context.remove_class("sync-pending")
        context.remove_class("sync-unavailable")
        if self.remote_status.state == "checking":
            context.add_class("sync-unavailable")
            message = "正在检查远程分支和版本标签。"
        elif pending:
            context.add_class("sync-pending")
            message = active_message if can_sync else (inactive_message or active_message)
        elif self.remote_status.state == "unavailable":
            context.add_class("sync-unavailable")
            message = inactive_message or self.remote_status.message
        else:
            context.add_class("sync-synced")
            message = self.remote_status.message
        button.set_tooltip_text(message)
        button.set_sensitive(pending and can_sync and not self.busy)

    def _refresh_remote_status(self) -> None:
        if self.busy:
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("checking", "操作进行中，完成后重新检查远程状态。"))
            return
        repository = self.repository
        try:
            snapshot = repository.sync_snapshot()
        except GitError as error:
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("unavailable", str(error)))
            return
        if self.remote_status_snapshot == snapshot and self.remote_status.state == "checking":
            return
        self._invalidate_remote_status()
        generation = self.remote_status_generation
        self.remote_status_snapshot = snapshot
        self._set_remote_status(RemoteSyncStatus("checking", "正在比较当前分支及所属版本标签，并检查推送权限，不上传版本。"))
        self.remote_checks_running += 1

        def worker() -> None:
            try:
                status = repository.remote_sync_status(snapshot)
            except Exception as error:
                status = RemoteSyncStatus("unavailable", f"无法检查远程状态：{error}\n请点击“刷新”重试。")
            GLib.idle_add(self._remote_status_finished, repository, generation, snapshot, status)

        threading.Thread(target=worker, daemon=True).start()

    def _remote_status_finished(self, repository, generation, snapshot, status) -> bool:
        self.remote_checks_running -= 1
        if not self.update_alive:
            return False
        return self._remote_status_complete(repository, generation, snapshot, status)

    def _remote_status_complete(
        self, repository: GitRepository, generation: int,
        snapshot: RemoteSyncSnapshot, status: RemoteSyncStatus,
    ) -> bool:
        if generation != self.remote_status_generation or repository is not self.repository or self.busy:
            return False
        try:
            current_snapshot = repository.sync_snapshot()
        except GitError as error:
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("unavailable", str(error)))
            return False
        if current_snapshot != snapshot:
            self._invalidate_remote_status()
            self._refresh_remote_status()
            return False
        self._set_remote_status(status)
        return False

    def selected_history(self) -> List[HistoryEntry]:
        model, paths = self.history_tree.get_selection().get_selected_rows()
        entries = []
        for path in paths:
            index = path.get_indices()[0]
            if 0 <= index < len(self.history_entries):
                entries.append(self.history_entries[index])
        return entries

    def on_open_workspace(self, _button) -> None:
        if self.busy or self._application_installing():
            return
        dialog = Gtk.FileChooserDialog(
            title="选择工作空间",
            parent=self,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "打开", Gtk.ResponseType.OK)
        dialog.set_current_folder(str(self.workspace_path or Path.home()))
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response == Gtk.ResponseType.OK and filename:
            self.load_workspace(Path(filename))

    def on_workspace_drop(self, _widget, context, _x, _y, selection, _info, timestamp) -> None:
        accepted = False
        try:
            uris = list(selection.get_uris() or []) if selection is not None else []
            if self.busy or self._application_installing():
                raise GitError("操作进行中，暂时不能切换工作空间。")
            if len(uris) != 1:
                raise GitError("一次只能拖入一个工作空间文件夹。")
            dropped = Gio.File.new_for_uri(uris[0])
            if dropped.get_uri_scheme() != "file":
                raise GitError("只支持从本机拖入文件夹。")
            path = dropped.get_path()
            if not path or not Path(path).is_dir():
                raise GitError("拖入的路径不是有效文件夹。")
            accepted = bool(self.load_workspace(Path(path)))
        except (GitError, OSError, GLib.Error, TypeError) as error:
            self.show_error(str(error))
        finally:
            Gtk.drag_finish(context, accepted, False, timestamp)

    def on_recent_popover_show(self, popover: Gtk.Popover) -> None:
        child = popover.get_child()
        if child:
            child.destroy()

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        content.set_border_width(6)
        paths = recent_workspaces()
        if not paths:
            empty = Gtk.Label(label="暂无最近工作空间", xalign=0)
            empty.set_sensitive(False)
            content.pack_start(empty, False, False, 8)
        else:
            for path in paths:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                label = f"当前  ·  {path}" if path == self.workspace_path else str(path)
                # GtkModelButton always interprets underscores as mnemonic markers.
                button = Gtk.ModelButton(text=label.replace("_", "__"))
                button.set_tooltip_text(str(path))
                button.connect("clicked", self.on_open_recent_workspace, path)
                row.pack_start(button, True, True, 0)
                remove_button = Gtk.Button.new_from_icon_name(
                    "window-close-symbolic", Gtk.IconSize.MENU
                )
                remove_button.set_relief(Gtk.ReliefStyle.NONE)
                remove_button.set_tooltip_text(f"从最近列表移除：{path}")
                remove_button.get_accessible().set_name(f"移除最近工作空间：{path}")
                remove_button.connect("clicked", self.on_remove_recent_workspace, path)
                row.pack_end(remove_button, False, False, 0)
                content.pack_start(row, False, False, 0)

            content.pack_start(Gtk.Separator(), False, False, 4)
            clear_button = Gtk.ModelButton(text="清空最近打开…")
            clear_button.set_property("icon", Gio.ThemedIcon.new("edit-clear-symbolic"))
            clear_button.connect("clicked", self.on_clear_recent_workspaces)
            content.pack_start(clear_button, False, False, 0)

        popover.add(content)
        content.show_all()

    def on_open_recent_workspace(self, _button, path: Path) -> None:
        self.recent_popover.popdown()
        if path == self.workspace_path:
            return
        self.load_workspace(path)

    def on_remove_recent_workspace(self, _button, path: Path) -> None:
        try:
            remove_recent_workspace(path)
            self.on_recent_popover_show(self.recent_popover)
            self._set_operation_status(f"已从最近列表移除：{path}")
        except (OSError, GitError, configparser.Error) as error:
            self.show_error(str(error))

    def on_clear_recent_workspaces(self, _button) -> None:
        self.recent_popover.popdown()
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.NONE,
            text="清空最近打开的工作空间？",
        )
        dialog.format_secondary_text(
            "只会清空最近列表，不会删除工作空间或更改当前工作空间。"
        )
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        clear_button = dialog.add_button("清空", Gtk.ResponseType.OK)
        clear_button.get_style_context().add_class("destructive-action")
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            clear_recent_workspaces()
            self._set_operation_status("最近打开的工作空间已清空")
        except (OSError, GitError, configparser.Error) as error:
            self.show_error(str(error))

    def on_refresh(self, _button) -> None:
        self.remote_sync_error = None
        self.refresh()

    def on_about(self, _button) -> None:
        dialog = Gtk.AboutDialog(transient_for=self, modal=True)
        dialog.set_program_name("Code Version Manager")
        dialog.set_version(APP_VERSION)
        dialog.set_comments("Git 工作空间版本管理器，支持本地版本与远程同步")
        dialog.set_logo_icon_name("code-version-manager")
        dialog.add_button("帮助", Gtk.ResponseType.HELP)
        dialog.add_button("检查更新", Gtk.ResponseType.APPLY)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.HELP:
            self.on_help(None)
        elif response == Gtk.ResponseType.APPLY:
            self.on_check_application_update(None)

    def on_publish_software(self, _item) -> None:
        if self.workspace_path is None or self._application_installing():
            return
        if self.software_release_dialog is None:
            self.software_release_dialog = SoftwareReleaseDialog(self)
            self.software_release_dialog.connect("destroy", lambda *_args: setattr(self, "software_release_dialog", None))
        else:
            self.software_release_dialog.present()

    def _schedule_application_update(self, _window) -> None:
        # map can occur again after minimizing; schedule once per application.
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            if application.automatic_update_finished or application.automatic_update_window is not None:
                return
            application.automatic_update_window = self
        if not getattr(self, "update_scheduled", False):
            self.update_scheduled = True
            self.update_timer = GLib.timeout_add_seconds(5, self._automatic_application_update)

    def _automatic_application_update(self) -> bool:
        self.update_timer = None
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            application.automatic_update_window = None
            application.automatic_update_finished = True
        if self.update_alive and application_update_due():
            self._check_application_update(False)
        return False

    def _destroy_application_updates(self, _window) -> None:
        self.update_alive = False
        self.update_cancel.set()
        if self.update_timer is not None:
            GLib.source_remove(self.update_timer)
            self.update_timer = None
        if self.update_dialog is not None:
            self.update_dialog.destroy()
        application = self.get_application()
        if isinstance(application, VersionManagerApplication) and application.automatic_update_window is self:
            application.automatic_update_window = None
            for window in application.main_windows():
                if window is not self:
                    window._schedule_application_update(window)
                    break

    def _update_target(self) -> Optional["VersionManagerWindow"]:
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            return application.claim_update_window(self)
        return self

    def _application_update_worker(self, operation, callback) -> None:
        application = self.get_application()
        coordinated = isinstance(application, VersionManagerApplication)
        if coordinated:
            application.update_workers += 1

        def worker() -> None:
            try:
                result, error = operation(), ""
            except Exception as exception:
                result, error = None, str(exception)
            GLib.idle_add(deliver, result, error)

        def deliver(result, error) -> bool:
            if coordinated:
                application.update_workers -= 1
            if self.update_alive:
                callback(result, error)
            return False

        threading.Thread(target=worker, daemon=not self.update_installing).start()

    def on_check_application_update(self, _button) -> None:
        target = self._update_target()
        if target is not self:
            if target is not None:
                target.on_check_application_update(None)
            return
        if self.update_downloading or self.update_installing:
            self.on_application_update_details(None)
            return
        self._check_application_update(True)

    def _check_application_update(self, manual: bool) -> None:
        target = self._update_target()
        if target is not self:
            if target is not None:
                target._check_application_update(manual)
            return
        if not self.update_alive or self.update_downloading or self.update_installing:
            return
        self.update_manual_check = self.update_manual_check or manual
        if self.update_checking:
            if manual:
                self.on_application_update_details(None)
            return
        if self.update_retry_until > time.time():
            self.update_manual_check = False
            if manual:
                self.on_application_update_details(None)
            return
        self.update_checking = True
        if manual:
            self.on_application_update_details(None)
            self.update_description.set_text("正在检查 GitHub 正式发行版…")

        def operation():
            try:
                release = check_application_update()
            except ApplicationUpdateRateLimitError as exception:
                return exception
            newer = release is not None and application_version_is_newer(release.version, APP_VERSION)
            return release, newer

        self._application_update_worker(operation, self._application_update_checked)

    def _application_update_checked(self, result, error: str) -> None:
        self.update_checking = False
        manual = self.update_manual_check
        self.update_manual_check = False
        if isinstance(result, ApplicationUpdateRateLimitError):
            self.update_retry_until = result.retry_at
            self.update_retry_warning = ""
            try:
                save_application_update_settings(retry_until=result.retry_at)
            except (OSError, configparser.Error, GitError) as exception:
                self.update_retry_warning = f"无法保存限流等待时间，本次运行仍将等待：{exception}"
            if manual:
                self.on_application_update_details(None)
            elif self.update_dialog is not None:
                self._refresh_application_update_dialog()
            return
        if error:
            if manual:
                self.on_application_update_details(None)
                self._show_application_update_error(error)
            return
        release, newer = result
        self.update_retry_until = 0
        self.update_retry_warning = ""
        save_error = ""
        try:
            save_application_update_settings(last_success=time.time(), retry_until=0)
        except (OSError, configparser.Error, GitError) as exception:
            save_error = f"检查已完成，但无法保存检查时间：{exception}"
        self.update_release = release if newer else None
        if self.downloaded_update and self.downloaded_update.release != self.update_release:
            self.downloaded_update = None
        self.update_notice.set_visible(newer)
        if newer:
            self.update_notice.set_tooltip_text(f"软件 {release.version} 已发布，点击查看并下载")
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            application.sync_update_notices()
        if manual or self.update_dialog is not None:
            self.on_application_update_details(None)
            if release is None:
                self.update_description.set_text("暂无已发布升级包。")
            elif not newer:
                self.update_description.set_text(f"当前软件 {APP_VERSION} 已是最新版本。")

        if save_error:
            self._set_operation_status(save_error, level="warning")
            if manual:
                self.update_description.set_text(self.update_description.get_text() + "\n" + save_error)

    def on_application_update_details(self, _button) -> None:
        target = self._update_target()
        if target is not self:
            if target is not None:
                target.on_application_update_details(None)
            return
        if self.update_dialog is not None:
            self.update_dialog.present()
            self._refresh_application_update_dialog()
            return
        dialog = Gtk.Dialog(title="软件更新", transient_for=self, modal=False)
        self.update_dialog = dialog
        dialog.set_default_size(620, 430)
        dialog.add_button("稍后处理", Gtk.ResponseType.CLOSE)
        dialog.add_button("下载升级包", UPDATE_DOWNLOAD_RESPONSE)
        dialog.add_button("取消下载", UPDATE_CANCEL_RESPONSE)
        dialog.add_button("安装更新", UPDATE_INSTALL_RESPONSE)
        dialog.add_button("重启软件", UPDATE_RESTART_RESPONSE)
        box = dialog.get_content_area()
        box.set_spacing(12)
        box.set_border_width(16)
        self.update_description = Gtk.Label(xalign=0)
        self.update_description.set_line_wrap(True)
        self.update_description.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.update_description.set_max_width_chars(70)
        self.update_description.set_selectable(True)
        box.pack_start(self.update_description, False, False, 0)
        self.update_notes = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.update_notes)
        box.pack_start(scroll, True, True, 0)
        self.update_progress = Gtk.ProgressBar(show_text=True)
        box.pack_start(self.update_progress, False, False, 0)
        dialog.connect("response", self._application_update_response)
        dialog.connect("delete-event", self._application_update_dialog_delete)
        dialog.connect("destroy", lambda *_args: setattr(self, "update_dialog", None))
        dialog.show_all()
        self._refresh_application_update_dialog()

    def _refresh_application_update_dialog(self) -> None:
        if self.update_dialog is None:
            return
        release = self.update_release
        ready = self.downloaded_update is not None
        installed = getattr(self, "update_installed", False)
        active = self.update_downloading or self.update_installing
        for response, visible, sensitive in (
            (UPDATE_DOWNLOAD_RESPONSE, bool(release) and not ready and not installed, not active and not self.update_checking),
            (UPDATE_CANCEL_RESPONSE, self.update_downloading, not self.update_cancel.is_set()),
            (UPDATE_INSTALL_RESPONSE, ready and not installed and installed_application(), not active),
            (UPDATE_RESTART_RESPONSE, installed, not active),
            (Gtk.ResponseType.CLOSE, True, not self.update_installing),
        ):
            button = self.update_dialog.get_widget_for_response(response)
            button.set_visible(visible)
            button.set_sensitive(sensitive)
        self.update_progress.set_visible(self.update_downloading)
        if not release:
            self.update_notes.get_buffer().set_text("")
        if release:
            self.update_description.set_text(f"当前软件：{APP_VERSION}    新版：{release.version}\n来源：{release.page_url}")
            self.update_notes.get_buffer().set_text(release.notes)
        elif self.update_checking:
            self.update_description.set_text("正在检查 GitHub 正式发行版…")
        else:
            self.update_description.set_text(f"当前软件：{APP_VERSION}")
        if self.downloaded_update:
            self.update_description.set_text(
                f"升级包已下载并校验：{self.downloaded_update.path}\n" +
                ("点击安装更新，由系统请求管理员授权。" if installed_application() else
                 "源码运行时请退出软件，参照 INSTALL.md 使用 APT 手动安装此 deb。")
            )
        if self.update_installing:
            self.update_description.set_text("正在请求系统授权并安装更新，请等待安装结束…")
        elif installed:
            self.update_description.set_text("软件更新已安装成功。点击“重启软件”，或稍后退出并重新启动。")
        if not active and not installed and not self.update_checking and self.update_retry_until > time.time():
            message = application_update_retry_message(self.update_retry_until)
            if self.update_retry_warning:
                message += "\n" + self.update_retry_warning
            if ready:
                self.update_description.set_text(self.update_description.get_text() + "\n" + message)
            else:
                self._show_application_update_error(message)

    def _show_application_update_error(self, error: str) -> None:
        if self.update_dialog is not None:
            self.update_description.set_text(error.splitlines()[0][:200])
            self.update_notes.get_buffer().set_text(error)

    def _application_update_dialog_delete(self, *_args) -> bool:
        if self.update_installing:
            return True
        if self.update_downloading:
            self.update_cancel.set()
        return False

    def _application_update_response(self, dialog, response: int) -> None:
        if self.update_installing:
            return
        if response == UPDATE_DOWNLOAD_RESPONSE:
            if self.update_release is None or self.update_downloading:
                return
            self.update_downloading = True
            self.update_cancel = threading.Event()
            self.update_progress.set_fraction(0)
            self.update_progress.set_text("准备下载…")
            self._refresh_application_update_dialog()
            last_progress = [0.0]

            def progress(done, total):
                now = time.monotonic()
                if now - last_progress[0] >= 0.1 or done == total:
                    last_progress[0] = now
                    GLib.idle_add(self._application_update_progress, done, total)

            release, cancel = self.update_release, self.update_cancel
            self._application_update_worker(
                lambda: download_application_update(release, cancel, progress),
                self._application_update_downloaded,
            )
        elif response == UPDATE_INSTALL_RESPONSE:
            self._install_downloaded_application_update()
        elif response == UPDATE_RESTART_RESPONSE:
            try:
                self._assert_application_install_idle()
            except GitError as error:
                self.update_description.set_text(str(error))
                return
            application = self.get_application()
            if application is not None:
                if isinstance(application, VersionManagerApplication):
                    application.prepare_restart()
                else:
                    self._flush_window_settings(self)
                application.restart_requested = True
                application.quit()
        elif response == UPDATE_CANCEL_RESPONSE or self.update_downloading:
            self.update_cancel.set()
            self._refresh_application_update_dialog()
            self.update_description.set_text("正在取消下载…")
        else:
            dialog.destroy()

    def _application_update_progress(self, done: int, total: int) -> bool:
        if self.update_alive and self.update_dialog is not None and self.update_downloading:
            self.update_progress.set_fraction(done / total)
            self.update_progress.set_text(f"{done * 100 // total}% · {format_storage_size(done)} / {format_storage_size(total)}")
        return False

    def _application_update_downloaded(self, update, error: str) -> None:
        self.update_downloading = False
        self.downloaded_update = update
        self._refresh_application_update_dialog()
        if error and self.update_dialog is not None:
            self._show_application_update_error(error)

    def _assert_application_install_idle(self) -> None:
        application = self.get_application()
        windows = application.main_windows() if isinstance(application, VersionManagerApplication) else [self]
        if self._application_installing():
            raise GitError("正在安装软件更新，请等待安装完成。")
        for window in windows:
            window._assert_window_install_idle()

    def _assert_window_install_idle(self) -> None:
        if self.update_checking or self.update_downloading:
            raise GitError("软件更新检查或下载尚未结束，请等待或取消后重试。")
        if self.software_release_dialog is not None and self.software_release_dialog.busy:
            raise GitError("软件发布操作尚未结束，请等待或取消后再安装更新或重启。")
        if self.busy or self.remote_checks_running:
            raise GitError("后台操作或比较工具尚未结束，请完成后重试。已下载升级包会保留。")
        if self.repository and self.repository.merge_state().active:
            raise GitError("请先完成或取消手动合并，再安装更新或重启软件。已下载升级包会保留。")

    def _install_downloaded_application_update(self) -> None:
        target = self._update_target()
        if target is not self:
            if target is not None:
                target.on_application_update_details(None)
            return
        if self.downloaded_update is None or not installed_application():
            return
        try:
            self._assert_application_install_idle()
        except GitError as error:
            self.update_description.set_text(str(error))
            return
        confirmation = Gtk.MessageDialog(
            transient_for=self.update_dialog, modal=True, message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL, text="安装软件更新？",
        )
        confirmation.format_secondary_text("安装期间暂停工作空间操作。系统将请求管理员授权，成功后需要重启软件。")
        response = confirmation.run()
        confirmation.destroy()
        if response != Gtk.ResponseType.OK or not self.update_alive:
            return
        try:
            self._assert_application_install_idle()
        except GitError as error:
            self.update_description.set_text(str(error))
            return
        self.update_installing = True
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            application.set_installing(True)
        self.busy = True
        self.branch_generation += 1
        self._invalidate_remote_status()
        for widget in (self.header, self.workspace_bar, self.main_actions, self.toolbar,
                       self.branch_bar, self.merge_bar, self.notebook,
                       self.info_action_button, self.clear_recovery_button):
            widget.set_sensitive(False)
        self._refresh_application_update_dialog()
        update = self.downloaded_update
        self._application_update_worker(lambda: install_application_update(update),
                                        self._application_update_installed)

    def _application_update_installed(self, result, error: str) -> None:
        self.update_installing = False
        application = self.get_application()
        if isinstance(application, VersionManagerApplication):
            application.set_installing(False)
        self._end_background()
        self.refresh(check_remote=False, update_remote=False)
        self.update_installed = not bool(error)
        self._refresh_application_update_dialog()
        if self.update_dialog is not None and error:
            self._show_application_update_error(error)

    def on_help(self, _button) -> None:
        if self.help_dialog is not None:
            self.help_dialog.present()
            return
        try:
            path = help_document_path()
            content = path.read_text(encoding="utf-8")
        except (GitError, OSError, UnicodeError) as error:
            self.show_error(str(error))
            return

        dialog = Gtk.Dialog(title="Code Version Manager 使用帮助", transient_for=self, modal=False)
        self.help_dialog = dialog
        dialog.set_destroy_with_parent(True)
        dialog.set_default_size(900, 700)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.connect("response", lambda widget, _response: widget.destroy())
        dialog.connect("destroy", lambda *_args: setattr(self, "help_dialog", None))

        view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        view.set_left_margin(20)
        view.set_right_margin(20)
        view.set_top_margin(16)
        view.set_bottom_margin(16)
        self._render_help_text(view.get_buffer(), content)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(view)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.show_all()

    @staticmethod
    def _render_help_text(buffer, markdown: str) -> None:
        heading_tags = {
            1: buffer.create_tag("help-heading-1", weight=Pango.Weight.BOLD, size_points=20.0),
            2: buffer.create_tag("help-heading-2", weight=Pango.Weight.BOLD, size_points=16.0),
            3: buffer.create_tag("help-heading-3", weight=Pango.Weight.BOLD, size_points=13.0),
        }
        bold_tag = buffer.create_tag("help-bold", weight=Pango.Weight.BOLD)
        code_tag = buffer.create_tag("help-code", family="monospace")
        pattern = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\))")
        in_code = False

        def inline(text: str, code: bool = False) -> None:
            if code:
                buffer.insert_with_tags(buffer.get_end_iter(), text + "\n", code_tag)
                return
            cursor = 0
            for match in pattern.finditer(text):
                if match.start() > cursor:
                    buffer.insert(buffer.get_end_iter(), text[cursor:match.start()])
                token = match.group(0)
                if token.startswith("**"):
                    buffer.insert_with_tags(buffer.get_end_iter(), token[2:-2], bold_tag)
                elif token.startswith("`"):
                    buffer.insert_with_tags(buffer.get_end_iter(), token[1:-1], code_tag)
                else:
                    link = re.fullmatch(r"\[([^\]]+)\]\(([^)]+)\)", token)
                    buffer.insert(buffer.get_end_iter(), f"{link.group(1)} ({link.group(2)})")
                cursor = match.end()
            if cursor < len(text):
                buffer.insert(buffer.get_end_iter(), text[cursor:])
            buffer.insert(buffer.get_end_iter(), "\n")

        for line in markdown.splitlines():
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                inline(line, code=True)
                continue
            heading = re.match(r"^(#{1,3})\s+(.*)$", line)
            if heading:
                level = len(heading.group(1))
                buffer.insert_with_tags(buffer.get_end_iter(), heading.group(2) + "\n", heading_tags[level])
                continue
            if re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*", line):
                continue
            table_cells = line.strip().strip("|").split("|") if "|" in line else None
            if table_cells is not None:
                inline("  |  ".join(cell.strip() for cell in table_cells))
                continue
            listing = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", line)
            if listing:
                marker = "• " if listing.group(2) in ("-", "*") else listing.group(2) + " "
                inline(listing.group(1) + marker + listing.group(3))
                continue
            inline(line)

    def on_settings(self, _button) -> None:
        try:
            configured_tool = self.repository.compare_tool() if self.repository else DEFAULT_COMPARE_TOOL
        except GitError:
            configured_tool = DEFAULT_COMPARE_TOOL
        account, configured_name, configured_email = git_default_settings()
        current_name, current_email = effective_git_identity(self.repository)
        dialog = Gtk.Dialog(title="设置", transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "保存", Gtk.ResponseType.OK)
        dialog.set_default_size(620, 520)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin=20)
        title = Gtk.Label(label="应用与工作空间设置", xalign=0)
        title.get_style_context().add_class("dialog-title")
        content.pack_start(title, False, False, 0)
        description = Gtk.Label(
            label=(
                "GitHub 账号、提交姓名和邮箱作为新工作空间启用版本管理时的默认值；"
                "非空姓名和邮箱也会预填到“Git 账号”窗口。保存这里不会修改已有仓库，"
                "只有在“Git 账号”中保存后才会应用。\n"
                "留空的身份字段沿用当前有效 Git 配置，仍未配置时使用本机默认身份。"
            ),
            xalign=0,
        )
        description.set_line_wrap(True)
        description.set_max_width_chars(72)
        content.pack_start(description, False, False, 0)
        grid = Gtk.Grid(column_spacing=14, row_spacing=10)
        account_entry = Gtk.Entry(text=account)
        account_entry.set_placeholder_text("GitHub 用户名或组织名")
        account_entry.set_hexpand(True)
        grid.attach(Gtk.Label(label="GitHub 账号", xalign=0), 0, 0, 1, 1)
        grid.attach(account_entry, 1, 0, 1, 1)
        account_note = Gtk.Label(
            label="仅用于未设置 origin 的工作空间显示 SSH 地址示例。",
            xalign=0,
        )
        account_note.set_line_wrap(True)
        account_note.set_max_width_chars(60)
        grid.attach(account_note, 0, 1, 2, 1)
        name_entry = Gtk.Entry(text=configured_name)
        name_entry.set_placeholder_text(f"未设置时使用当前 Git：{current_name}")
        name_entry.set_hexpand(True)
        grid.attach(Gtk.Label(label="默认提交姓名", xalign=0), 0, 2, 1, 1)
        grid.attach(name_entry, 1, 2, 1, 1)
        email_entry = Gtk.Entry(text=configured_email)
        email_entry.set_placeholder_text(f"未设置时使用当前 Git：{current_email}")
        email_entry.set_hexpand(True)
        grid.attach(Gtk.Label(label="默认提交邮箱", xalign=0), 0, 3, 1, 1)
        grid.attach(email_entry, 1, 3, 1, 1)
        combo = Gtk.ComboBoxText()
        for tool_id, (tool_label, _command) in COMPARE_TOOLS.items():
            combo.append(tool_id, tool_label)
        combo.set_active_id(configured_tool)
        combo.set_hexpand(True)
        combo.set_tooltip_text("选择发布版本比较时使用的图形对比工具")
        grid.attach(Gtk.Label(label="对比工具", xalign=0), 0, 4, 1, 1)
        grid.attach(combo, 1, 4, 1, 1)
        note = Gtk.Label(
            label="支持 Beyond Compare、Meld 和 KDiff3。所选工具需要先安装；默认使用 Beyond Compare。",
            xalign=0,
        )
        note.set_line_wrap(True)
        note.set_max_width_chars(60)
        grid.attach(note, 0, 5, 2, 1)
        content.pack_start(grid, False, False, 0)
        auto_update = Gtk.CheckButton(label="自动检查软件更新")
        auto_update.set_active(application_update_settings()[0])
        auto_update.set_tooltip_text("启动后在后台检查 GitHub 正式发行版，成功检查的间隔至少 24 小时")
        content.pack_start(auto_update, False, False, 0)
        # content.pack_start(
        #     Gtk.Label(label=f"当前工作空间：{self.workspace_path}", xalign=0),
        #     False, False, 0,
        # )
        dialog.get_content_area().add(content)
        dialog.show_all()
        response = dialog.run()
        if response == Gtk.ResponseType.OK:
            try:
                save_git_default_settings(
                    account_entry.get_text(), name_entry.get_text(), email_entry.get_text(),
                )
                save_application_update_settings(automatic=auto_update.get_active())
                if self.repository:
                    self.repository.configure_compare_tool(combo.get_active_id())
                    self._set_operation_status("应用和工作空间设置已保存")
                else:
                    self._set_operation_status("Git 默认设置已保存")
            except (GitError, OSError, ValueError) as error:
                dialog.destroy()
                self.show_error(str(error))
                return
        dialog.destroy()

    def on_git_account(self, _button) -> None:
        if self.workspace_path is None or self._application_installing():
            return
        repository = self.repository
        dialog = Gtk.Dialog(title="Git 账号与远程仓库", transient_for=self, modal=True)
        dialog.add_buttons(
            "取消", Gtk.ResponseType.CANCEL,
            "保存配置", Gtk.ResponseType.APPLY,
            "保存并验证连接", Gtk.ResponseType.OK,
        )
        dialog.get_widget_for_response(Gtk.ResponseType.APPLY).set_tooltip_text(
            "保存当前工作空间的仓库地址、提交身份和超时设置；不连接远程仓库"
        )
        dialog.get_widget_for_response(Gtk.ResponseType.OK).set_tooltip_text(
            "先保存配置，再检查仓库读取和推送权限；不上传提交或标签，完成后弹窗显示结果"
        )
        dialog.set_default_size(760, 560)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=18)
        grid = Gtk.Grid(column_spacing=14, row_spacing=12)
        configured_remote = repository.remote_url() if repository else ""
        provider = repository.git_provider() if repository else GIT_PROVIDER_GITHUB
        gitlab_host = repository.gitlab_host() if repository else GITLAB_DEFAULT_HOST
        suggested_remote = provider_suggested_ssh_remote(configured_remote, provider, gitlab_host)
        configured_account, _configured_name, _configured_email = git_default_settings()
        remote_placeholder = provider_ssh_example(
            provider, workspace_repository_name(self.workspace_path.name), configured_account, gitlab_host,
        )
        default_name, default_email = git_account_identity(repository)
        values = [
            ("SSH 仓库地址", suggested_remote or configured_remote, remote_placeholder),
            (
                "提交姓名",
                default_name,
                "Git 提交作者姓名",
            ),
            (
                "提交邮箱",
                default_email,
                "name@example.com",
            ),
        ]
        entries = []
        for row, (label, value, placeholder) in enumerate(values):
            entry = Gtk.Entry(text=value)
            entry.set_placeholder_text(placeholder)
            entry.set_hexpand(True)
            grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            if row == 0:
                open_repository = Gtk.Button(label="打开网页")
                open_repository.set_tooltip_text("在浏览器中打开此 SSH 地址对应的仓库页面")
                open_repository.connect(
                    "clicked",
                    lambda _button: self.open_repository_web_page(dialog, entries[0]),
                )
                grid.attach(open_repository, 2, row, 1, 1)
            entries.append(entry)
        if suggested_remote:
            source = "已读取当前工作空间的 origin 地址。"
            if suggested_remote != configured_remote.strip():
                source = "已根据当前工作空间的 GitHub origin 地址转换为 SSH；保存后生效。"
        else:
            if configured_account:
                source = (
                    f"SSH 地址示例：{remote_placeholder}\n"
                    "示例中的 GitHub 账号来自“设置”，可在那里修改；请确认仓库已创建。"
                )
            else:
                source = (
                    f"SSH 地址示例：{remote_placeholder}\n"
                    "请在“设置”中填写仓库所属的 GitHub 账号或组织名，或直接在上方填写完整地址；"
                    "并确认仓库已创建。"
                )
        address_hint = Gtk.Label(label=source, xalign=0)
        address_hint.set_selectable(True)
        address_hint.set_line_wrap(True)
        address_hint.set_max_width_chars(72)
        push_timeout = Gtk.SpinButton.new_with_range(1, MAX_PUSH_TIMEOUT // 60, 1)
        try:
            configured_timeout = repository.push_timeout_seconds() if repository else PUSH_TIMEOUT
        except GitError:
            configured_timeout = PUSH_TIMEOUT
        push_timeout.set_value(configured_timeout / 60)
        push_timeout.set_tooltip_text("仅限制推送传输时长，连接验证仍为 120 秒；超时不删除本地版本")
        advanced_grid = Gtk.Grid(column_spacing=14, row_spacing=8, margin_top=8)
        provider_combo = Gtk.ComboBoxText()
        provider_combo.append(GIT_PROVIDER_GITHUB, "GitHub")
        provider_combo.append(GIT_PROVIDER_GITLAB, "GitLab")
        provider_combo.set_active_id(provider)
        provider_combo.set_hexpand(True)
        advanced_grid.attach(Gtk.Label(label="Git 服务商", xalign=0), 0, 0, 1, 1)
        advanced_grid.attach(provider_combo, 1, 0, 1, 1)
        gitlab_host_entry = Gtk.Entry(text=gitlab_host)
        gitlab_host_entry.set_placeholder_text("https://gitlab.com")
        gitlab_host_entry.set_hexpand(True)
        gitlab_host_label = Gtk.Label(label="GitLab 实例", xalign=0)
        advanced_grid.attach(gitlab_host_label, 0, 1, 1, 1)
        advanced_grid.attach(gitlab_host_entry, 1, 1, 1, 1)
        advanced_grid.attach(Gtk.Label(label="推送超时（分钟）", xalign=0), 0, 2, 1, 1)
        advanced_grid.attach(push_timeout, 1, 2, 1, 1)
        timeout_notice = Gtk.Label(
            label="推送超时默认 15 分钟，范围 1–60 分钟，仅用于实际上传。连接和推送预检查的时限为 120 秒。",
            xalign=0,
        )
        timeout_notice.set_line_wrap(True)
        timeout_notice.set_max_width_chars(68)
        advanced_grid.attach(timeout_notice, 0, 3, 2, 1)
        advanced = Gtk.Expander(label="高级设置：服务商和推送超时")
        advanced.add(advanced_grid)
        gitlab_host_row = [gitlab_host_label, gitlab_host_entry]
        def update_provider_controls(*_args) -> None:
            selected_provider = provider_combo.get_active_id() or GIT_PROVIDER_GITHUB
            is_gitlab = selected_provider == GIT_PROVIDER_GITLAB
            for widget in gitlab_host_row:
                widget.set_visible(is_gitlab)
            host = gitlab_host_entry.get_text() or GITLAB_DEFAULT_HOST
            try:
                placeholder = provider_ssh_example(
                    selected_provider, workspace_repository_name(self.workspace_path.name),
                    configured_account, host,
                )
                entries[0].set_placeholder_text(placeholder)
            except GitError:
                pass
            try:
                normalized_gitlab_host = validate_gitlab_host(host)
            except GitError:
                normalized_gitlab_host = GITLAB_DEFAULT_HOST
            try:
                current_origin_provider = provider_for_remote(configured_remote, host)
            except GitError:
                current_origin_provider = infer_git_provider(configured_remote)
            origin_coordinates = remote_host_and_path(configured_remote)
            if configured_remote and current_origin_provider and current_origin_provider != selected_provider:
                origin_label = "GitLab" if current_origin_provider == GIT_PROVIDER_GITLAB else "GitHub"
                selected_label = "GitLab" if selected_provider == GIT_PROVIDER_GITLAB else "GitHub"
                text = (
                    f"当前 origin 可识别为 {origin_label}，所选服务商为 {selected_label}。"
                    "已保留原地址；如需切换仓库，请手动填写目标仓库 SSH 地址。"
                )
            elif (configured_remote and selected_provider == GIT_PROVIDER_GITLAB and origin_coordinates
                  and origin_coordinates[0] != urlsplit(normalized_gitlab_host).hostname):
                text = "当前 origin 主机与所选 GitLab 实例不同。已保留原地址；如需切换仓库，请手动填写目标 SSH 地址。"
            elif suggested_remote and suggested_remote != configured_remote.strip():
                text = "已根据当前 origin 转换为 SSH 地址；保存后生效。"
            elif configured_remote:
                text = "已读取当前工作空间的 origin 地址；切换服务商不会自动改写它。"
            elif selected_provider == GIT_PROVIDER_GITLAB:
                text = f"SSH 地址示例：{entries[0].get_placeholder_text()}；可在地址中填写用户或嵌套组路径。"
            elif configured_account:
                text = f"SSH 地址示例：{entries[0].get_placeholder_text()}；GitHub 账号来自“设置”。"
            else:
                text = f"SSH 地址示例：{entries[0].get_placeholder_text()}；GitHub 账号来自“设置”。"
            address_hint.set_text(text)
            provider_label = "GitLab" if is_gitlab else "GitHub"
            create_remote.set_label(f"创建 {provider_label} 仓库（网页）")
            create_remote.set_tooltip_text(
                f"打开 {provider_label} 的仓库创建页面；登录并确认后才会创建"
            )
            ssh_settings.set_label(f"{provider_label} SSH 公钥设置")
        provider_combo.connect("changed", update_provider_controls)
        gitlab_host_entry.connect("changed", update_provider_controls)
        remote_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        create_remote = Gtk.Button(label="创建远程仓库（网页）")
        create_remote.set_tooltip_text("打开 GitHub 创建页面；登录并确认后才会创建，已有仓库无需重复创建")
        create_remote.connect(
            "clicked", lambda _button: self.open_github_repository_creation(
                dialog, entries[0], provider_combo.get_active_id() or GIT_PROVIDER_GITHUB,
                gitlab_host_entry.get_text(),
            )
        )
        ssh_settings = Gtk.Button(label="SSH 公钥设置")
        ssh_settings.connect("clicked", lambda _button: self.show_ssh_public_keys(
            dialog, entries[2].get_text(), provider_combo.get_active_id() or GIT_PROVIDER_GITHUB,
            gitlab_host_entry.get_text(),
        ))
        remote_actions.pack_start(create_remote, False, False, 0)
        remote_actions.pack_start(ssh_settings, False, False, 0)
        notice = Gtk.Label(
            label="提交姓名和邮箱用于记录作者，SSH 密钥决定登录身份。服务商选择只保存在当前工作空间，"
            "不会自动修改已有 origin；请核对地址后保存。\n"
            "创建仓库会打开服务商网页，需自行登录并确认；创建后填写完整 SSH 地址。\n"
            "“保存配置”：仅保存到当前工作空间，不连接远程。\n"
            "“保存并验证连接”：保存后检查连接和推送权限，不上传版本。\n"
            "发布版本只保存到本地；两个同步按钮按当前分支范围显示差异，确认后覆盖。",
            xalign=0,
        )
        notice.set_line_wrap(True)
        notice.set_max_width_chars(72)
        content.pack_start(grid, False, False, 0)
        content.pack_start(address_hint, False, False, 0)
        content.pack_start(remote_actions, False, False, 0)
        content.pack_start(advanced, False, False, 0)
        content.pack_start(notice, False, False, 0)
        dialog.get_content_area().add(content)
        dialog.show_all()
        update_provider_controls()
        while True:
            response = dialog.run()
            if response not in (Gtk.ResponseType.OK, Gtk.ResponseType.APPLY):
                dialog.destroy()
                return
            remote_url, name, email = [entry.get_text() for entry in entries]
            try:
                remote_url = validate_remote_url(remote_url)
                validate_git_identity(name, email)
                selected_provider = provider_combo.get_active_id() or GIT_PROVIDER_GITHUB
                selected_gitlab_host = (
                    validate_gitlab_host(gitlab_host_entry.get_text())
                    if selected_provider == GIT_PROVIDER_GITLAB
                    else repository.gitlab_host() if repository else GITLAB_DEFAULT_HOST
                )
                if repository is None:
                    repository = create_repository(self.workspace_path)
                    self.repository = repository
                repository.configure_remote(
                    remote_url, name, email,
                    push_timeout=push_timeout.get_value_as_int() * 60,
                    git_provider=selected_provider,
                    gitlab_host=selected_gitlab_host,
                )
            except (GitError, OSError, ValueError) as error:
                self.show_error(str(error))
                continue
            dialog.destroy()
            self.remote_sync_error = None
            self.refresh(check_remote=False)
            if response == Gtk.ResponseType.OK:
                self.run_background(
                    "正在验证连接与推送权限（不上传版本）...", repository.check_remote_connection,
                    "远程验证完成。", show_result=True,
                )
            else:
                self._set_operation_status("SSH 配置已保存，尚未验证连接；可重新打开“Git 账号”进行验证。")
            return

    def open_github_repository_creation(
        self, dialog, remote_entry, provider: str = GIT_PROVIDER_GITHUB,
        gitlab_host: str = GITLAB_DEFAULT_HOST,
    ) -> None:
        try:
            url = provider_repository_creation_url(
                provider, remote_entry.get_text(), self.workspace_path.name, gitlab_host,
            )
            Gtk.show_uri_on_window(dialog, url, Gdk.CURRENT_TIME)
        except (GitError, GLib.Error, OSError) as error:
            self.show_error(str(error))


    def open_repository_web_page(self, dialog, remote_entry) -> None:
        try:
            url = repository_web_url(remote_entry.get_text())
            Gtk.show_uri_on_window(dialog, url, Gdk.CURRENT_TIME)
        except (GitError, GLib.Error, OSError) as error:
            self.show_error(str(error))


    def show_ssh_public_keys(
        self, parent, email: str = "", provider: str = GIT_PROVIDER_GITHUB,
        gitlab_host: str = GITLAB_DEFAULT_HOST,
    ) -> None:
        provider = validate_git_provider(provider)
        gitlab_host = validate_gitlab_host(gitlab_host)
        provider_label = "GitHub" if provider == GIT_PROVIDER_GITHUB else "GitLab"
        ssh_host = "github.com" if provider == GIT_PROVIDER_GITHUB else urlsplit(gitlab_host).hostname
        key_url = provider_ssh_key_url(provider, gitlab_host)
        dialog = Gtk.Dialog(title=f"{provider_label} SSH 公钥设置", transient_for=parent, modal=True)
        dialog.add_buttons("关闭", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(720, 640)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=18)
        notice = Gtk.Label(
            label=f"1. 已有密钥可直接复制公钥；没有时填写邮箱并生成。\n"
            f"2. 打开 {provider_label} 页面添加公钥，再返回“Git 账号”验证连接。"
            "仅将 .pub 公钥添加到服务商。\n"
            f"首次连接请在终端运行 ssh -T git@{ssh_host}，核对官方主机指纹。"
            "加密私钥请先用 ssh-add 解锁。",
            xalign=0,
        )
        notice.set_line_wrap(True)
        notice.set_max_width_chars(72)
        content.pack_start(notice, False, False, 0)
        key_grid = Gtk.Grid(column_spacing=14, row_spacing=8)
        email_entry = Gtk.Entry(text=email)
        email_entry.set_placeholder_text("name@example.com")
        email_entry.set_hexpand(True)
        passphrase_entry = Gtk.Entry(visibility=False)
        passphrase_entry.set_placeholder_text("可选；设置后使用密钥前需用 ssh-add 解锁")
        confirmation = Gtk.Entry(visibility=False)
        confirmation.set_placeholder_text("再次输入密钥口令")
        for row, (label, entry) in enumerate((
            ("密钥邮箱", email_entry), ("密钥口令（可选）", passphrase_entry), ("确认口令", confirmation),
        )):
            key_grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
            key_grid.attach(entry, 1, row, 1, 1)
        content.pack_start(key_grid, False, False, 0)
        generation_notice = Gtk.Label(
            label="密钥邮箱作为公钥备注。点击后在本机 ~/.ssh 中生成 Ed25519 密钥；"
            "已有同名文件时使用新文件名。私钥保存在本机，界面只显示公钥。",
            xalign=0,
        )
        generation_notice.set_line_wrap(True)
        generation_notice.set_max_width_chars(72)
        content.pack_start(generation_notice, False, False, 0)
        generate_button = Gtk.Button(label="生成新的 SSH 密钥")
        generate_button.set_halign(Gtk.Align.START)
        content.pack_start(generate_button, False, False, 0)
        status = Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        status.set_selectable(True)
        status.set_max_width_chars(72)
        content.pack_start(status, False, False, 0)
        keys = {}
        selector = Gtk.ComboBoxText()
        key_usage = Gtk.Label(xalign=0)
        key_usage.set_line_wrap(True)
        key_usage.set_selectable(True)
        key_usage.set_max_width_chars(72)
        key_view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.CHAR)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(90)
        scroll.add(key_view)
        copy_button = Gtk.Button(label="复制所选公钥")

        def select_key(combo) -> None:
            path = combo.get_active_id()
            key_view.get_buffer().set_text(keys.get(path, ""))
            if path:
                private_path = str(Path(path).with_suffix(""))
                key_usage.set_text("加载或解锁所选密钥的终端命令：ssh-add " + shlex.quote(private_path))
            else:
                key_usage.set_text("")

        def reload_keys(selected: Optional[str] = None) -> None:
            keys.clear()
            keys.update(ssh_public_keys())
            selector.remove_all()
            for path in keys:
                selector.append(path, path)
            if selected in keys:
                selector.set_active_id(selected)
            elif keys:
                selector.set_active(0)
            copy_button.set_sensitive(bool(keys))
            selector.set_sensitive(bool(keys))
            status.set_text(
                f"已找到本机 .pub 公钥，可直接复制并添加到 {provider_label} 账号。" if keys else
                "未找到可用的 .pub 公钥。请在上方填写邮箱，点击“生成新的 SSH 密钥”。"
            )

        def copy_key(_button) -> None:
            public = keys.get(selector.get_active_id())
            if public:
                clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                clipboard.set_text(public, -1)
                clipboard.store()
                status.set_text(
                    f"公钥已复制。请打开 {provider_label} 的 SSH 公钥设置页面，"
                    "将完整公钥添加到账号并保存，用途需包含身份验证。"
                )

        def finish_generation(path: Optional[Path], error: Optional[str], encrypted: bool = False) -> bool:
            dialog.set_deletable(True)
            dialog.set_response_sensitive(Gtk.ResponseType.CLOSE, True)
            key_grid.set_sensitive(True)
            generate_button.set_sensitive(True)
            passphrase_entry.set_text("")
            confirmation.set_text("")
            if error:
                status.set_text("生成失败：" + error)
                return False
            reload_keys(str(path) + ".pub")
            message = (
                f"密钥已生成，公钥：{path}.pub\n"
                f"请复制下方 .pub 公钥并添加到 {provider_label} 账号，再返回验证连接。"
            )
            if path.name != "id_ed25519" or encrypted:
                message += "\n使用前请在终端执行：ssh-add " + shlex.quote(str(path))
            status.set_text(message)
            return False

        def generate(_button) -> None:
            key_email = email_entry.get_text().strip()
            passphrase = passphrase_entry.get_text()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+", key_email):
                status.set_text("请输入有效的密钥邮箱，例如 name@example.com。")
                email_entry.grab_focus()
                return
            if passphrase != confirmation.get_text():
                status.set_text("两次输入的密钥口令不一致，请重新输入。")
                return
            dialog.set_deletable(False)
            dialog.set_response_sensitive(Gtk.ResponseType.CLOSE, False)
            key_grid.set_sensitive(False)
            generate_button.set_sensitive(False)
            status.set_text("正在本机生成 Ed25519 密钥…")

            def worker() -> None:
                try:
                    path = generate_ssh_key(key_email, passphrase)
                except Exception as error:
                    GLib.idle_add(finish_generation, None, str(error))
                else:
                    GLib.idle_add(finish_generation, path, None, bool(passphrase))

            threading.Thread(target=worker, daemon=True).start()

        selector.connect("changed", select_key)
        copy_button.connect("clicked", copy_key)
        generate_button.connect("clicked", generate)

        def protect_generation(dialog, _response) -> None:
            if not generate_button.get_sensitive():
                dialog.stop_emission_by_name("response")

        dialog.connect("response", protect_generation)
        dialog.connect("delete-event", lambda *_args: not generate_button.get_sensitive())
        content.pack_start(selector, False, False, 0)
        content.pack_start(key_usage, False, False, 0)
        content.pack_start(scroll, True, True, 0)
        content.pack_start(copy_button, False, False, 0)
        reload_keys()
        link = Gtk.LinkButton.new_with_label(key_url, f"打开 {provider_label} 添加 SSH 公钥")
        link.set_halign(Gtk.Align.START)
        content.pack_start(link, False, False, 0)
        page_scroll = Gtk.ScrolledWindow()
        page_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page_scroll.add(content)
        dialog.get_content_area().pack_start(page_scroll, True, True, 0)
        dialog.show_all()
        dialog.run()
        dialog.destroy()


    @staticmethod
    def _format_ref_oid(object_id: Optional[str]) -> str:
        return object_id[:12] if object_id else "（不存在）"

    @staticmethod
    def _sync_commit_text(commit: Optional[SyncCommit], object_id: Optional[str]) -> str:
        if not object_id:
            return "不存在"
        if not commit:
            return f"提交详情暂不可用\n引用：{object_id[:12]}"
        versions = "、".join(commit.versions) or "未标记版本"
        lines = [
            f"版本：{versions}", f"提交时间：{commit.date}",
            f"提交说明：{commit.subject}", f"提交：{commit.oid[:12]}",
        ]
        if commit.version_note:
            lines.append(f"版本说明：{commit.version_note}")
        if object_id != commit.oid:
            lines.append(f"标签对象：{object_id[:12]}")
        return "\n".join(lines)

    @staticmethod
    def _sync_label(text: str, style: str = "") -> Gtk.Label:
        label = Gtk.Label(label=text, xalign=0, yalign=0)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(2)  # Pango.WrapMode.WORD_CHAR
        label.set_max_width_chars(48)
        label.set_hexpand(True)
        label.set_selectable(True)
        if style:
            label.get_style_context().add_class(style)
        return label

    def _confirm_sync_direction(self, direction: str, status: RemoteSyncStatus) -> bool:
        snapshot = status.snapshot
        scoped = snapshot is not None and snapshot.scope == "branch"
        label = GitRepository._sync_scope_label(snapshot) if snapshot is not None else "全部分支和版本标签"
        if direction == "local":
            title = "确认以远程覆盖本地" + label + "？"
            description = (
                label + "将变为 origin 的状态；范围内的本地独有项将被删除。"
                "本地独有提交和标签会保存在恢复点；未提交修改和未跟踪文件会先保存，"
                "完成后可恢复。会把可能被远程目标覆盖的被忽略文件移到恢复点。共享正式标签也将被统一，非版本标签不参与同步。"
            )
            action = "覆盖本地"
            differences = status.local_changes
        else:
            title = "确认以本地覆盖远程" + label + "？"
            description = (
                label + "将变为本地状态；范围内的远程独有项将被删除。"
                "远程旧引用会先下载并保存在本机恢复点；远程协作者可能需要重新同步。"
                "共享正式标签也将被统一。非版本标签不参与整仓同步。"
            )
            action = "覆盖远程"
            differences = status.remote_changes
        if scoped:
            description = (
                f"只覆盖{label}，允许回退、替换同名标签和删除范围内来源不存在的标签。"
                "其他分支及其标签不参与此次同步。覆盖前保留本机恢复点。"
            )
            if direction == "local":
                description += "未提交修改和未跟踪文件会先保存；可能冲突的忽略文件移至恢复目录。"
                if snapshot.branch_ref not in dict(status.remote_refs):
                    description += "远程已不存在当前分支：将删除本地当前分支，返回本地 main；main 不随此次同步更新。"
        remarks_only = bool(differences) and all(remark_version(item.ref) is not None for item in differences)
        if remarks_only:
            description = "本次只同步版本备注，以所选来源覆盖，包含清空备注；覆盖前保留本机恢复点。"
        dialog = Gtk.Dialog(title=title, transient_for=self, modal=True)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        confirm = dialog.add_button(action, Gtk.ResponseType.OK)
        confirm.get_style_context().add_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.set_default_size(900, 680)
        self._add_maximize_button(dialog)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=16)
        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        summary.get_style_context().add_class("sync-summary")
        if status.comparisons:
            branch = status.comparisons[0]
            summary.pack_start(self._sync_label(
                f"{branch.name}：{branch.summary}", "sync-heading",
            ), False, False, 0)
            summary.pack_start(self._sync_label(branch.effect(direction), "sync-effect"), False, False, 0)
        summary.pack_start(self._sync_label(
            "本次方向：远程 → 本地（以远程为准）" if direction == "local"
            else "本次方向：本地 → 远程（以本地为准）",
        ), False, False, 0)
        content.pack_start(summary, False, False, 0)
        content.pack_start(self._sync_label(
            "请核对两端备注，选择要保留的内容。" if remarks_only else
            "新旧依据提交的先后关系判断；提交时间和版本号供核对。未提交的工作区修改不参与新旧判断。",
            "sync-note",
        ), False, False, 0)

        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        changed_refs = {difference.ref for difference in differences}
        for comparison in status.comparisons:
            if comparison.difference.ref not in changed_refs and comparison is not status.comparisons[0]:
                continue
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            row.get_style_context().add_class("sync-comparison")
            row.pack_start(self._sync_label(
                f"{comparison.name}  ·  {comparison.summary}", "sync-heading",
            ), False, False, 0)
            sides = Gtk.Grid(column_spacing=24, row_spacing=6, column_homogeneous=True)
            local_title = "本地（将被更新）" if direction == "local" else "本地（来源）"
            remote_title = "远程（来源）" if direction == "local" else "远程（将被覆盖）"
            sides.attach(self._sync_label(local_title, "sync-heading"), 0, 0, 1, 1)
            sides.attach(self._sync_label(remote_title, "sync-heading"), 1, 0, 1, 1)
            for column, commit, oid in ((0, comparison.local, comparison.difference.local_oid),
                                        (1, comparison.remote, comparison.difference.remote_oid)):
                text = ((commit.version_note if commit else "") or "（空）") if (
                    remark_version(comparison.difference.ref) is not None
                ) else self._sync_commit_text(commit, oid)
                sides.attach(self._sync_label(text), column, 1, 1, 1)
            row.pack_start(sides, False, False, 0)
            row.pack_start(self._sync_label(comparison.effect(direction), "sync-effect"), False, False, 0)
            rows.pack_start(row, False, False, 0)
        if not status.comparisons:
            rows.pack_start(self._sync_label("暂时无法判断新旧，请核对以下引用差异。"), False, False, 0)
            for difference in differences:
                rows.pack_start(self._sync_label(
                    f"{difference.ref}\n本地：{self._format_ref_oid(difference.local_oid)}\n"
                    f"远程：{self._format_ref_oid(difference.remote_oid)}",
                ), False, False, 8)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(230)
        scroll.add(rows)
        content.pack_start(scroll, True, True, 0)
        if status.comparison_error:
            error_label = self._sync_label("部分提交详情获取失败，无法确认新旧。可取消后刷新重试。", "sync-effect")
            error_label.set_tooltip_text(status.comparison_error)
            content.pack_start(error_label, False, False, 0)
        content.pack_start(self._sync_label(description, "sync-note"), False, False, 0)
        dialog.get_content_area().pack_start(content, True, True, 0)
        dialog.show_all()
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def _sync_direction(self, direction: str) -> None:
        repository = self.repository
        status = self.remote_status
        if not repository or self.busy:
            return
        can_sync = status.can_sync_local if direction == "local" else status.can_sync_remote
        if not can_sync:
            return
        try:
            snapshot = repository.sync_snapshot()
        except GitError as error:
            self._invalidate_remote_status()
            self._set_remote_status(RemoteSyncStatus("unavailable", str(error)))
            return
        if snapshot != self.remote_status_snapshot:
            self._refresh_remote_status()
            return
        if not self._confirm_sync_direction(direction, status):
            return
        if direction == "local":
            operation = lambda: repository.sync_local_from_remote(snapshot, status)
            busy = "正在以远程覆盖本地..."
        else:
            operation = lambda: repository.sync_remote_from_local(snapshot, status)
            busy = "正在以本地覆盖远程..."
        self.remote_sync_error = None
        self.run_background(busy, operation, "当前分支及所属版本标签、备注已按所选方向覆盖。", remote_sync=True)

    def on_sync_local(self, _button) -> None:
        self._sync_direction("local")

    def on_sync_remote(self, _button) -> None:
        self._sync_direction("remote")

    def on_advanced_sync(self, _button) -> None:
        repository = self.repository
        if not repository or self.busy:
            return
        def inspect():
            snapshot = repository.sync_snapshot(scope="all")
            return repository.remote_sync_status(snapshot)
        self.run_background(
            "正在检查高级整仓覆盖范围…", inspect, "",
            result_callback=lambda status: self._background_advanced_sync_ready(repository, status),
        )

    def _background_advanced_sync_ready(self, repository: GitRepository, status: RemoteSyncStatus) -> bool:
        self._end_background()
        if repository is not self.repository:
            return False
        dialog = Gtk.Dialog(title="高级整仓覆盖", transient_for=self, modal=True)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        local_button = dialog.add_button("以远程覆盖整个本地", 1)
        remote_button = dialog.add_button("以本地覆盖整个远程", 2)
        css_class = {
            "synced": "sync-synced", "pending": "sync-pending",
        }.get(status.state, "sync-unavailable")
        for button, can_sync, message in (
            (local_button, status.can_sync_local, status.local_message),
            (remote_button, status.can_sync_remote, status.remote_message),
        ):
            button.get_style_context().add_class(css_class)
            button.set_sensitive(status.state == "pending" and can_sync)
            tooltip = "无需覆盖" if status.state == "synced" else (message or status.message)
            button.set_tooltip_text(tooltip)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.get_content_area().add(Gtk.Label(
            label="此操作会按所选来源更新另一端；来源独有项新增，目标独有项删除。\n\n"
                  + status.message,
            wrap=True, xalign=0, margin=16,
        ))
        dialog.show_all()
        response = dialog.run()
        dialog.destroy()
        if repository is not self.repository:
            return False
        if response not in (1, 2):
            self.refresh()
            return False
        if status.state == "synced":
            self.refresh()
            self._set_operation_status("两端已一致，无需覆盖。")
            return False
        direction = "local" if response == 1 else "remote"
        can_sync = status.can_sync_local if direction == "local" else status.can_sync_remote
        if status.state != "pending" or not can_sync:
            self.refresh()
            return False
        if not self._confirm_sync_direction(direction, status):
            self.refresh()
            return False
        operation = (lambda: repository.sync_local_from_remote(status.snapshot, status)) if direction == "local" else (
            lambda: repository.sync_remote_from_local(status.snapshot, status)
        )
        self.run_background("正在执行高级整仓覆盖…", operation, "整仓覆盖已完成。", remote_sync=True)
        return False

    def on_return_main(self, _bar, response) -> None:
        if response != Gtk.ResponseType.OK:
            return
        if self.info_mode == "empty":
            self.on_open_workspace(None)
            return
        if self.info_mode == "unversioned":
            self.on_enable_versioning()
            return
        if not self.repository:
            return
        repo = self.repository
        previous = repo.last_working_branch()
        if not previous or not any(branch.name == previous for branch in repo.local_branches()):
            self.branch_combo.grab_focus()
            self.branch_combo.popup()
            return
        self.run_background("正在返回工作分支…", lambda: repo.switch_branch(previous), "已返回工作分支。")

    def on_save_version(self, _button) -> None:
        if not self.repository:
            return
        repository = self.repository
        try:
            default_version = repository.next_version()
        except GitError as error:
            self.show_error(str(error))
            return
        metadata = self.prompt_version_metadata(display_version(default_version))
        if not metadata:
            return
        version, message = metadata
        deleted = repository.filter_ignored(repository.deleted_files())
        ignored_removals = repository.ignored_tracked_files()
        groups = top_level_package_groups(self.workspace_path, deleted)
        allowed = set(repository.filter_ignored(expand_package_groups(groups, list(groups))))
        groups = {
            entry: [path for path in paths if path in allowed]
            for entry, paths in groups.items()
            if not paths or any(path in allowed for path in paths)
        }
        entries = list(groups)
        if not entries and not ignored_removals:
            self.show_error("工作空间中没有可以封装的文件。")
            return
        default_files = self.repository.default_package_files()
        changed_paths = self.repository.changed_paths()
        default_entries = set(top_level_groups_for_paths(groups, default_files))
        default_entries.update(top_level_groups_for_paths(groups, changed_paths))
        changed_entries = top_level_groups_for_paths(groups, changed_paths)
        selected_entries = self.prompt_file_selection(
            entries,
            sorted(default_entries),
            changed_entries,
            title="选择工作空间顶层文件或目录",
            deleted_entries=[entry for entry in entries if not groups[entry]],
            ignored_removals=ignored_removals,
        )
        if selected_entries is None:
            return
        selected = expand_package_groups(groups, selected_entries)
        self.run_background(
            "正在发布版本...",
            lambda: repository.save_version(
                version, message, selected, selected_scopes=selected_entries,
            ),
            f"版本 {version} 已发布到本地。需要上传时请单独点击“覆盖远程”。",
        )

    def on_enable_versioning(self) -> None:
        if self.workspace_path is None or self._application_installing():
            return
        try:
            prepare_workspace_release_files(self.workspace_path)
        except (GitError, OSError) as error:
            self.show_error(str(error))
            return
        groups = top_level_package_groups(self.workspace_path)
        groups.pop(WORKSPACE_CHANGELOG, None)
        entries = list(groups)
        if not entries:
            self.show_error("工作空间中没有可以封装的文件。")
            return
        selected_entries = self.prompt_file_selection(
            entries,
            entries,
            [],
            title="选择工作空间顶层文件或目录",
        )
        if selected_entries is None:
            return
        selected = expand_package_groups(groups, selected_entries)
        metadata = self.prompt_version_metadata("v0.0.1")
        if not metadata:
            return
        version, message = metadata

        def initialize() -> None:
            initialize_repository(
                self.workspace_path, version, message, selected,
            )

        self.run_background(
            "正在启用版本管理...",
            initialize,
            f"首个版本 {version} 已发布到本地。",
            reload_workspace=True,
        )

    def prompt_file_selection(
        self,
        files: Sequence[str],
        selected_files: Sequence[str],
        changed_files: Sequence[str],
        title: str = "选择版本封装文件",
        deleted_entries: Sequence[str] = (),
        ignored_removals: Sequence[str] = (),
    ) -> Optional[List[str]]:
        dialog = FileSelectionDialog(
            self, files, selected_files, changed_files, title=title,
            deleted_entries=deleted_entries, ignored_removals=ignored_removals,
        )
        dialog.show_all()
        response = dialog.run()
        selected = dialog.selected_files()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return None
        if not selected and not ignored_removals:
            self.show_error("至少选择一个需要封装的文件、目录或已删除项。")
            return None
        return selected

    def prompt_version_metadata(self, default_version: str):
        title = "发布正式版本" if self.repository and self.repository.current_branch() == "main" else "发布预发布版本"
        dialog = Gtk.Dialog(title=title, transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "继续", Gtk.ResponseType.OK)
        dialog.set_default_size(720, 500)
        dialog.set_size_request(560, 360)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=18)
        content.set_hexpand(True)
        content.set_vexpand(True)
        version_row = Gtk.Grid(column_spacing=12)
        version_row.set_hexpand(True)
        version_entry = Gtk.Entry(text=default_version)
        version_entry.set_hexpand(True)
        version_row.attach(Gtk.Label(label="版本号", xalign=0), 0, 0, 1, 1)
        version_row.attach(version_entry, 1, 0, 1, 1)
        changes_view, changes_scroll = self._build_changes_editor()
        changes_buffer = changes_view.get_buffer()

        def load_changes(entry):
            message = workspace_version_message(self.workspace_path, entry.get_text().strip())
            if message is not None:
                changes_buffer.set_text(message)

        version_entry.connect("changed", load_changes)
        load_changes(version_entry)
        content.pack_start(version_row, False, False, 0)
        content.pack_start(Gtk.Label(
            label="main 发布正式版；开发分支发布带分支名的 beta 版本。Git 网站的标签页仍展示全仓库标签。",
            xalign=0, wrap=True,
        ), False, False, 0)
        content.pack_start(
            Gtk.Label(label="改动内容（每行一条）", xalign=0), False, False, 0
        )
        content.pack_start(changes_scroll, True, True, 0)
        dialog.get_content_area().pack_start(content, True, True, 0)
        dialog.show_all()
        version_entry.grab_focus()
        version_entry.select_region(0, -1)
        response = dialog.run()
        buffer = changes_view.get_buffer()
        message = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True).strip()
        result = (version_entry.get_text().strip(), message)
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return None
        if not result[1]:
            self.show_error("请填写修改说明。")
            return None
        return result

    def prompt_version_message(self, version: str, current_message: str) -> Optional[str]:
        dialog = Gtk.Dialog(title=f"修改 {version} 的说明", transient_for=self, modal=True)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "保存", Gtk.ResponseType.OK)
        dialog.set_default_size(720, 500)
        dialog.set_size_request(560, 360)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=18)
        content.set_hexpand(True)
        content.set_vexpand(True)
        content.pack_start(Gtk.Label(label="改动内容（每行一条）", xalign=0), False, False, 0)
        changes_view, changes_scroll = self._build_changes_editor(current_message)
        content.pack_start(changes_scroll, True, True, 0)
        dialog.get_content_area().pack_start(content, True, True, 0)
        dialog.show_all()
        changes_view.grab_focus()
        response = dialog.run()
        buffer = changes_view.get_buffer()
        message = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True).strip()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return None
        if not message:
            self.show_error("请填写修改说明。")
            return None
        return message

    @staticmethod
    def _build_changes_editor(initial_message: str = ""):
        changes_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
        changes_view.set_hexpand(True)
        changes_view.set_vexpand(True)
        changes_view.set_left_margin(10)
        changes_view.set_right_margin(10)
        changes_view.set_top_margin(8)
        changes_view.set_bottom_margin(8)
        changes_view.get_buffer().set_text(initial_message)
        changes_scroll = Gtk.ScrolledWindow()
        changes_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        changes_scroll.set_shadow_type(Gtk.ShadowType.IN)
        changes_scroll.set_min_content_height(280)
        changes_scroll.set_hexpand(True)
        changes_scroll.set_vexpand(True)
        changes_scroll.add(changes_view)
        return changes_view, changes_scroll

    def on_edit_version_message(self, _button) -> None:
        if not self.repository:
            return
        selected = self.selected_history()
        if len(selected) != 1:
            self.show_error("请在版本历史中选择一个需要修改说明的版本。")
            return
        if selected[0].read_only:
            self.show_error("所选版本是继承的正式版本或属于其他分支，只能比较和导出。")
            return
        versions = [tag for tag in selected[0].tags if parse_version_tag(tag)]
        if len(versions) != 1:
            self.show_error("所选记录没有唯一的版本标签，无法修改说明。")
            return
        version = versions[0]
        label = display_version(version)
        try:
            current_message = self.repository.version_message(version)
        except GitError as error:
            self.show_error(str(error))
            return
        message = self.prompt_version_message(label, current_message)
        if message is None:
            return
        self.run_background(
            "正在更新修改说明...",
            lambda: self.repository.update_version_message(version, message),
            f"版本 {label} 的修改说明已更新。",
        )

    def on_compare_versions(self, _button) -> None:
        selected = self.selected_history()
        if len(selected) != 2:
            self.show_error("请在版本历史中按住 Ctrl 选择两个版本。")
            return
        positions = [self.history_entries.index(entry) for entry in selected]
        older = selected[positions.index(max(positions))]
        newer = selected[positions.index(min(positions))]
        self.run_background(
            "对比工具已打开...",
            lambda: self.repository.compare(older.reference, newer.reference),
            "版本比较已关闭。",
        )

    def on_compare_current(self, _button) -> None:
        if not self.repository:
            return
        selected = self.selected_history()
        if len(selected) != 1:
            self.show_error("请在版本历史中选择一个要与当前工作空间比较的版本。")
            return
        entry = selected[0]
        self.run_background(
            "对比工具已打开...",
            lambda: self.repository.compare(entry.reference),
            "版本与当前工作空间的比较已关闭。",
        )

    def on_download_version(self, _button) -> None:
        selected = self.selected_history()
        if len(selected) != 1:
            self.show_error("请在版本历史中选择一个需要下载的版本。")
            return
        entry = selected[0]
        version_name = reference_folder_name(display_version(entry.tags[0]), "version") if entry.tags else entry.short_commit
        default_name = f"{self.workspace_path.name}_{version_name}.zip"
        dialog = Gtk.FileChooserDialog(
            title="下载版本",
            parent=self,
            action=Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "下载", Gtk.ResponseType.OK)
        dialog.set_current_name(default_name)
        dialog.set_do_overwrite_confirmation(True)
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response == Gtk.ResponseType.OK and filename:
            self.run_background(
                "正在下载版本...",
                lambda: self.repository.export(entry.reference, Path(filename)),
                f"版本已下载到 {filename}",
            )

    def on_delete_version(self, _button) -> None:
        if not self.repository or self.busy:
            return
        selected = self.selected_history()
        if len(selected) != 1:
            self.show_error("请在版本历史中选择一个需要删除的版本。")
            return
        entry = selected[0]
        if entry.read_only:
            self.show_error("所选版本是继承的正式版本或属于其他分支，不能在当前分支删除。")
            return
        versions = [tag for tag in entry.tags if parse_version_tag(tag)]
        if len(versions) != 1:
            self.show_error("所选记录没有唯一的版本标签，无法删除。")
            return
        version = versions[0]
        repository = self.repository
        self.run_background(
            "正在检查版本删除条件…", lambda: repository.preview_version_deletion(version), "",
            result_callback=lambda plan: self._background_version_deletion_ready(repository, plan),
        )

    def _background_version_deletion_ready(
        self, repository: GitRepository, plan: VersionDeletionPlan,
    ) -> bool:
        if repository is not self.repository:
            return False
        self._end_background()
        version = plan.version
        label = display_version(version)

        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text=f"确定删除版本 {label}？",
        )
        description = f"当前分支：{plan.branch}。\n“仅删除版本”保留 Git 提交。\n"
        if plan.can_delete_commit:
            description += (
                f"“删除版本及提交”将使 {plan.branch} 从 {plan.head_oid[:12]} 退回 {plan.parent_oid[:12]}，"
                "当前文件保留为未提交修改。\n"
                "已有暂存内容会保留；此时被删除提交的改动也会成为暂存中的修改。\n"
                "操作前保存本地恢复点；远程由之后的“覆盖远程”更新。"
            )
        else:
            description += "无法删除该版本的提交：" + plan.commit_error
        dialog.format_secondary_text(description)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        delete_tag_button = dialog.add_button("仅删除版本", DELETE_TAG_RESPONSE)
        delete_tag_button.get_style_context().add_class("destructive-action")
        delete_commit_button = dialog.add_button(
            "删除版本及提交", DELETE_COMMIT_RESPONSE
        )
        delete_commit_button.get_style_context().add_class("destructive-action")
        delete_commit_button.set_sensitive(plan.can_delete_commit)
        if plan.commit_error:
            delete_commit_button.set_tooltip_text(plan.commit_error)
        response = dialog.run()
        dialog.destroy()
        if repository is not self.repository:
            return False
        if response == DELETE_TAG_RESPONSE:
            operation = lambda: repository.delete_version(version, expected=plan)
            busy = "正在删除版本..."
            success = f"版本 {label} 已删除，Git 提交已保留。"
        elif response == DELETE_COMMIT_RESPONSE and plan.can_delete_commit:
            operation = lambda: repository.delete_latest_version_commit(version, expected=plan)
            busy = "正在删除版本及提交..."
            success = f"版本 {label} 及其 Git 提交已删除，当前文件和原有暂存内容已保留。"
        else:
            self.refresh()
            return False
        self.run_background(busy, operation, success)
        return False

    def _refresh_recovery_cleanup_button(self) -> None:
        reason = ""
        if not self.repository:
            reason = "请先打开已启用版本管理的工作空间。"
        elif self.busy:
            reason = "操作进行中，请等待完成后再清理。"
        else:
            try:
                self.repository._assert_no_operation()
            except GitError as error:
                reason = str(error)
        self.clear_recovery_button.set_sensitive(not reason)
        self.clear_recovery_button.set_tooltip_text(reason or "清理当前工作空间的历史恢复备份；保留可能含未恢复修改的恢复点。")

    def on_clear_recovery_files(self, _button) -> None:
        if not self.repository or self.busy:
            return
        repository = self.repository
        generation = self.branch_generation + 1
        self.run_background(
            "正在检查恢复文件…", repository.plan_recovery_cleanup, "",
            result_callback=lambda plan: self._background_recovery_cleanup_ready(repository, generation, plan),
            error_callback=lambda message: self._background_recovery_cleanup_failed(repository, generation, message),
        )

    def _background_recovery_cleanup_ready(
        self, repository: GitRepository, generation: int, plan: RecoveryCleanupPlan,
    ) -> bool:
        if repository is not self.repository or generation != self.branch_generation:
            return False
        self._end_background()
        description = (
            f"目录：{plan.root}\n"
            f"可清理 {len(plan.entries)} 个恢复点，备份文件占用 {format_storage_size(plan.size)}。\n"
            f"保留 {len(plan.preserved)} 项：含工作区 stash、被移走的忽略文件或无法安全清理的目录。\n"
            "清理包括对应的应用恢复引用，之后无法再使用这些历史恢复点。\n"
            "统计仅包含备份文件，不包含 Git 对象空间。"
        )
        if not plan.entries:
            description = f"目录：{plan.root}\n没有可清理的恢复文件。"
            if plan.preserved:
                description += f"\n已保留 {len(plan.preserved)} 项：\n" + "\n".join(
                    f"{name}：{reason}" for name, reason in plan.preserved)
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.WARNING if plan.entries else Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.NONE,
            text="清空历史恢复文件？" if plan.entries else "没有可清理的恢复文件",
        )
        dialog.format_secondary_text(description)
        dialog.add_button("取消" if plan.entries else "关闭", Gtk.ResponseType.CANCEL)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        if plan.entries:
            button = dialog.add_button("清空恢复文件", Gtk.ResponseType.OK)
            button.get_style_context().add_class("destructive-action")
        response = dialog.run()
        dialog.destroy()
        if repository is not self.repository or generation != self.branch_generation:
            return False
        if response == Gtk.ResponseType.OK and plan.entries:
            next_generation = self.branch_generation + 1
            self.run_background(
                "正在清理恢复文件…", lambda: repository.clear_recovery_files(plan), "",
                result_callback=lambda message: self._background_recovery_cleanup_complete(
                    repository, next_generation, message),
                error_callback=lambda message: self._background_recovery_cleanup_failed(
                    repository, next_generation, message),
            )
        else:
            self._background_recovery_cleanup_complete(repository, generation, "已取消恢复文件清理。" if plan.entries else "没有可清理的恢复文件。")
        return False

    def _background_recovery_cleanup_complete(
        self, repository: GitRepository, generation: int, message: str,
    ) -> bool:
        if repository is not self.repository or generation != self.branch_generation:
            return False
        self._end_background()
        self.refresh(update_remote=False)
        self._set_remote_status(RemoteSyncStatus("unavailable", "恢复文件检查或清理已结束；点击“刷新”重新检查远程状态。"))
        failed = message.startswith("恢复文件清理结果") and "失败 0 个" not in message
        self._set_operation_status(message, level="warning" if failed else "info")
        if message.startswith("恢复文件清理结果"):
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.INFO if "失败 0 个" in message else Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.CLOSE, text="恢复文件清理结果",
            )
            dialog.format_secondary_text(message)
            dialog.run()
            dialog.destroy()
        return False

    def _background_recovery_cleanup_failed(
        self, repository: GitRepository, generation: int, message: str,
    ) -> bool:
        if repository is not self.repository or generation != self.branch_generation:
            return False
        self._background_recovery_cleanup_complete(repository, generation, "恢复文件操作未完成。")
        self.show_error(message)
        return False

    def on_view_changelog(self, _button) -> None:
        if not self.repository or self.busy:
            return
        all_versions = self.history_scope_combo.get_active_id() == "all"
        try:
            content = self.repository.changelog_text(current_branch_only=not all_versions)
        except GitError as error:
            self.show_error(str(error))
            return
        dialog = Gtk.Dialog(title="版本管理 CHANGELOG", transient_for=self, modal=True,
                            destroy_with_parent=True, use_header_bar=False)
        download = self._command_button("下载 CHANGELOG", "document-save-symbolic", self.on_download_changelog)
        self.changelog_download_button = download

        def clear_download_button(_dialog) -> None:
            if self.changelog_download_button is download:
                self.changelog_download_button = None

        dialog.connect("destroy", clear_download_button)
        dialog.get_action_area().pack_start(download, False, False, 0)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(760, 560)
        self._add_maximize_button(dialog)
        text = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        text.get_buffer().set_text(content)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(text)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.show_all()
        try:
            dialog.run()
        finally:
            dialog.destroy()

    def on_download_changelog(self, _button) -> None:
        if not self.repository or self.busy:
            return
        repository = self.repository
        all_versions = self.history_scope_combo.get_active_id() == "all"
        dialog = Gtk.FileChooserDialog(
            title="下载 CHANGELOG",
            parent=_button.get_toplevel() if _button is not None else self,
            action=Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "下载", Gtk.ResponseType.OK)
        dialog.set_current_folder(str(repository.path))
        dialog.set_current_name(WORKSPACE_CHANGELOG)
        dialog.set_do_overwrite_confirmation(True)
        try:
            response = dialog.run()
            filename = dialog.get_filename() if response == Gtk.ResponseType.OK else None
        finally:
            dialog.destroy()
        if filename and repository is self.repository and not self.busy:
            if _button is not None and _button is not self.changelog_download_button:
                return
            destination = Path(filename)
            self.run_background(
                "正在下载 CHANGELOG...",
                lambda: repository.download_changelog(destination, all_versions=all_versions),
                f"CHANGELOG 已下载到 {destination}",
            )

    def on_history_activated(self, _tree, path, _column) -> None:
        indices = path.get_indices() if path is not None else ()
        if not self.repository or self.busy or not indices:
            return
        index = indices[0]
        if not 0 <= index < len(self.history_entries):
            return
        entry = self.history_entries[index]
        if _column is self.remark_column:
            if entry.read_only:
                self.prompt_version_remark(display_version(entry.reference), entry.remark, read_only=True)
                return
            repository = self.repository
            self.run_background(
                "正在读取版本备注…", lambda: repository.preview_version_remark(entry.reference), "",
                result_callback=lambda snapshot: self._background_remark_ready(repository, snapshot),
                error_callback=lambda error: self._remark_operation_failed(repository, error),
            )
            return
        if _column in self.history_compare_columns:
            self.on_compare_selected(None)
            return
        if _column not in (None, self.version_column):
            return
        try:
            details = self.repository.commit_details(entry.reference)
        except GitError as error:
            self.show_error(str(error))
            return
        dialog = Gtk.Dialog(title="版本详情", transient_for=self, modal=True)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(760, 520)
        text = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
        text.get_buffer().set_text(details)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(text)
        dialog.get_content_area().pack_start(scroll, True, True, 0)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _background_remark_ready(self, repository: GitRepository, snapshot: VersionRemarkSnapshot) -> bool:
        if repository is not self.repository:
            return False
        self._end_background()
        text = self.prompt_version_remark(display_version(snapshot.version), snapshot.text)
        if repository is not self.repository:
            return False
        if text is None or text == snapshot.text:
            self.refresh()
            return False
        self.run_background(
            "正在保存版本备注…",
            lambda: repository.update_version_remark(snapshot.version, text, expected=snapshot), "",
            result_callback=lambda _result: self._remark_operation_complete(repository),
            error_callback=lambda error: self._remark_operation_failed(repository, error),
        )
        return False

    def _remark_operation_complete(self, repository: GitRepository) -> bool:
        if repository is not self.repository:
            return False
        return self._background_complete("版本备注已保存到本地，可通过“覆盖远程”上传。")

    def _remark_operation_failed(self, repository: GitRepository, error: str) -> bool:
        if repository is not self.repository:
            return False
        return self._background_failed(error)

    def prompt_version_remark(self, version: str, initial: str, read_only: bool = False) -> Optional[str]:
        dialog = Gtk.Dialog(title=f"{'查看' if read_only else '编辑'}备注 · {version}", transient_for=self, modal=True)
        dialog.add_button("关闭" if read_only else "取消", Gtk.ResponseType.CANCEL)
        if not read_only:
            dialog.add_button("保存", Gtk.ResponseType.OK)
        dialog.set_default_size(540, 340)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=14)
        view, scroll = self._build_changes_editor(initial)
        view.set_editable(not read_only)
        scroll.set_min_content_height(160)
        shortcuts = Gtk.Box(spacing=8)
        for label, text in (("测试中", "测试中"), ("已更新现场", "已更新现场"), ("清空", "")):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _button, value=text: view.get_buffer().set_text(value))
            shortcuts.pack_start(button, False, False, 0)
        if not read_only:
            content.pack_start(shortcuts, False, False, 0)
        content.pack_start(scroll, True, True, 0)
        content.pack_start(Gtk.Label(
            label="此版本备注只读，请切换到所属分支后编辑。" if read_only else
                  "可留空；保存后点击“覆盖远程”上传备注。", xalign=0,
        ), False, False, 0)
        dialog.get_content_area().add(content)
        dialog.show_all()
        view.grab_focus()
        response = dialog.run()
        buffer = view.get_buffer()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True).strip()
        dialog.destroy()
        return text if response == Gtk.ResponseType.OK else None

    def run_background(
        self, busy: str, operation, success: str, reload_workspace: bool = False,
        show_result: bool = False, remote_sync: bool = False,
        merge_preview: bool = False, result_callback=None, error_callback=None,
    ) -> None:
        if self.busy or self._application_installing():
            return
        self.busy = True
        self.branch_generation += 1
        self._invalidate_remote_status()
        self._set_remote_status(RemoteSyncStatus("checking", "操作进行中，完成后重新检查远程状态。"))
        self.header.set_sensitive(False)
        self.workspace_bar.set_sensitive(False)
        self.main_actions.set_sensitive(False)
        self.toolbar.set_sensitive(False)
        if self.changelog_download_button is not None:
            self.changelog_download_button.set_sensitive(False)
        self.branch_bar.set_sensitive(False)
        self.merge_bar.set_sensitive(False)
        self.notebook.set_sensitive(False)
        self.info_action_button.set_sensitive(False)
        self.clear_recovery_button.set_sensitive(False)
        self._set_operation_status(busy, record=False)
        started = time.monotonic()
        repository = self.repository
        self.background_generation += 1
        generation = self.background_generation

        def current() -> bool:
            return (self.background_alive and generation == self.background_generation
                    and repository is self.repository)

        def update_elapsed() -> bool:
            if not current() or not self.busy:
                return False
            elapsed = int(time.monotonic() - started)
            self._set_operation_status(f"{busy} · 已等待 {elapsed} 秒", record=False)
            return True

        self.background_timer = GLib.timeout_add_seconds(1, update_elapsed)

        def deliver(result, error) -> bool:
            if not current():
                return False
            if error is not None:
                if error_callback is not None:
                    error_callback(error)
                else:
                    self._background_failed(error, remote_sync)
            elif result_callback is not None:
                result_callback(result)
            elif merge_preview:
                self._background_merge_ready(result)
            else:
                message = result if isinstance(result, str) and result else success
                self._background_complete(message, reload_workspace, show_result)
            return False

        def worker() -> None:
            try:
                result, error = operation(), None
            except Exception as exception:
                result, error = None, str(exception)
            GLib.idle_add(deliver, result, error)

        threading.Thread(target=worker, daemon=True).start()

    def _background_complete(
        self, message: str, reload_workspace: bool = False, show_result: bool = False
    ) -> bool:
        self._end_background()
        if reload_workspace:
            self.load_workspace(self.workspace_path)
        else:
            self.refresh()
        self._set_operation_status(
            message, level="warning" if "结果待确认" in message else "info",
        )
        if "本地已删除，远程删除结果待确认" in message:
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.CLOSE, text="本地已删除，远程结果待确认",
            )
            dialog.format_secondary_text(message)
            dialog.run()
            dialog.destroy()
            return False
        if "未提交修改和未跟踪文件保存在" in message and self.repository:
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.NONE,
                text="本地已按远程状态同步",
            )
            dialog.format_secondary_text(
                message + "\n\n可以现在恢复同步前的未提交修改和未跟踪文件；"
                "恢复可能与当前远程文件产生冲突。"
            )
            dialog.add_button("稍后处理", Gtk.ResponseType.CANCEL)
            restore = dialog.add_button("恢复同步前修改", Gtk.ResponseType.OK)
            response = dialog.run()
            dialog.destroy()
            if response == Gtk.ResponseType.OK:
                try:
                    restored = self.repository.restore_local_sync_changes()
                    self.refresh()
                    self._set_operation_status(restored)
                except GitError as error:
                    self.show_error(str(error))
            return False
        if show_result:
            limited = "未检查推送权限" in message
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.WARNING if limited else Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.CLOSE,
                text="连接成功，推送尚未验证" if limited else "连接及推送预检查通过",
            )
            remote_url = self.repository.remote_url() if self.repository else ""
            dialog.format_secondary_text(f"仓库：{remote_url}\n\n{message}")
            dialog.run()
            dialog.destroy()
        return False

    def _background_failed(self, message: str, remote_sync: bool = False) -> bool:
        if remote_sync:
            self.remote_sync_error = message
        self._end_background()
        self.refresh()
        self.show_error(message)
        return False

    def _end_background(self) -> None:
        self.busy = False
        if self.background_timer is not None:
            GLib.source_remove(self.background_timer)
            self.background_timer = None
        self.header.set_sensitive(True)
        self.workspace_bar.set_sensitive(True)
        self.main_actions.set_sensitive(True)
        self.toolbar.set_sensitive(True)
        if self.changelog_download_button is not None:
            self.changelog_download_button.set_sensitive(True)
        self.branch_bar.set_sensitive(True)
        self.merge_bar.set_sensitive(True)
        self.notebook.set_sensitive(True)
        self.info_action_button.set_sensitive(True)
        self._refresh_recovery_cleanup_button()
        self._update_history_actions()

    def show_error(self, message: str) -> None:
        self._set_operation_status(message, summary="操作未完成", level="error")
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text="操作未完成",
        )
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()

    @staticmethod
    def _save_repository_path(path: Path) -> None:
        save_workspace_history(path)


class VersionManagerApplication(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.installing = False
        self.update_owner: Optional[VersionManagerWindow] = None
        self.update_workers = 0
        self.automatic_update_window: Optional[VersionManagerWindow] = None
        self.automatic_update_finished = False
        self.installation_widgets: List[Tuple[Gtk.Widget, bool]] = []
        action = Gio.SimpleAction.new("new-window", None)
        action.connect("activate", lambda *_args: self.new_window())
        self.add_action(action)
        self.set_accels_for_action("app.new-window", ["<Primary><Shift>n"])

    def main_windows(self) -> List[VersionManagerWindow]:
        return [window for window in self.get_windows()
                if isinstance(window, VersionManagerWindow) and window.background_alive]

    def find_workspace_window(
        self, path: Path, common: Optional[Path], *, exclude=None,
    ) -> Optional[VersionManagerWindow]:
        for window in self.main_windows():
            if window is exclude or window.workspace_path is None:
                continue
            if window.workspace_path == path:
                return window
            if common is not None:
                other_common = window.workspace_common_directory
                if other_common is None and window.repository is not None:
                    other_common = (window.workspace_path / window.repository.run(
                        ["rev-parse", "--git-common-dir"],
                    ).strip()).resolve()
                if common == other_common:
                    return window
        return None

    def new_window(self, initial_path: Optional[Path] = None) -> Optional[VersionManagerWindow]:
        if self.installing:
            if self.update_owner is not None:
                self.update_owner.on_application_update_details(None)
            return None
        window = VersionManagerWindow(self, initial_path)
        window.show_all()
        window.refresh()
        self.sync_update_notices()
        window.present()
        return window

    def do_activate(self) -> None:
        self.new_window(configured_repository() if not self.main_windows() else None)

    def claim_update_window(self, window: VersionManagerWindow) -> Optional[VersionManagerWindow]:
        if not window.update_alive:
            return None
        owner = self.update_owner
        if owner is not None and owner.update_alive:
            return owner
        if self.update_workers:
            window._set_operation_status("正在结束已关闭窗口的软件更新任务，请稍后重试。", record=False)
            return None
        if owner is not None:
            for name in ("update_release", "downloaded_update", "update_retry_until",
                         "update_retry_warning", "update_installed"):
                if hasattr(owner, name):
                    setattr(window, name, getattr(owner, name))
        self.update_owner = window
        return window

    def sync_update_notices(self) -> None:
        owner = self.update_owner
        if owner is None:
            return
        for window in self.main_windows():
            window.update_notice.set_visible(owner.update_release is not None)
            if owner.update_release is not None:
                window.update_notice.set_tooltip_text(
                    f"软件 {owner.update_release.version} 已发布，点击查看并下载",
                )

    def set_installing(self, installing: bool) -> None:
        self.installing = installing
        self.lookup_action("new-window").set_enabled(not installing)
        if installing:
            # Include existing transient dialogs, which have their own sensitivity.
            update_dialog = self.update_owner.update_dialog if self.update_owner is not None else None
            for window in Gtk.Window.list_toplevels():
                parent = window
                while parent is not None and not isinstance(parent, VersionManagerWindow):
                    parent = parent.get_transient_for()
                if parent in self.main_windows() and window is not update_dialog:
                    self.installation_widgets.append((window, window.get_sensitive()))
                    window.set_sensitive(False)
        else:
            for widget, sensitive in self.installation_widgets:
                widget.set_sensitive(sensitive)
            self.installation_widgets.clear()

    def prepare_restart(self) -> None:
        # Flush and destroy every window before main() replaces the old process.
        for window in self.main_windows():
            window._flush_window_settings(window)
            window.destroy()


def configured_repository() -> Path:
    environment_path = os.environ.get("CODE_VERSION_MANAGER_REPOSITORY")
    if environment_path:
        return Path(environment_path)
    config_file = settings_file_path()
    parser = _read_settings(config_file)
    if config_file.exists():
        saved = parser.get("repository", "path", fallback="")
        if saved and Path(saved).expanduser().is_dir():
            return Path(saved)
    return DEFAULT_REPOSITORY


def main() -> int:
    application = VersionManagerApplication()
    try:
        result = application.run(sys.argv)
        if getattr(application, "restart_requested", False):
            # run() has left the old main loop; exec closes its D-Bus connection.
            os.execv("/usr/bin/code-version-manager", ["/usr/bin/code-version-manager"])
        return result
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
