"""Ghim đúng một phiên Devin tồn tại trong Git worktree liên kết — fail closed.

Mọi lời gọi Devin (web lẫn CLI) phải resume đúng session_id đã ghim tại gốc
worktree; thiếu pin, pin cũ, nhiều ứng viên, không phải worktree liên kết
hoặc phiên đang bận đều báo lỗi trước khi gửi prompt — không tự tạo phiên,
không đổi pin, không fallback sang backend khác.

`lease()` chỉ xếp hàng các lời gọi do chính Xưởng phát ra (một flock trên
file pin) — nó không khoá những phiên Devin Desktop/CLI khác của người dùng.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import paths

PIN = ".xuong-devin-session"
_VALID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


class SessionError(RuntimeError):
    """Mọi lỗi phiên: thông báo ngắn tiếng Việt, không đuôi output tiến trình."""


def _pin_flags() -> int:
    """Cờ đọc pin an toàn; OS thiếu cờ -> fail closed, không AttributeError."""
    try:
        return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    except AttributeError as e:
        raise SessionError(
            "hệ điều hành không hỗ trợ đọc pin an toàn") from e


def _open_pin(marker: Path) -> int:
    """Mở pin no-follow + nonblocking (FIFO/socket không treo)."""
    try:
        return os.open(marker, _pin_flags())
    except FileNotFoundError:
        raise
    except OSError as e:
        raise SessionError("không truy cập được pin phiên Devin") from e


def _pin_id(fd: int) -> str:
    """ID hợp lệ từ FD pin đã mở no-follow; sai định dạng -> SessionError."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or not 1 <= st.st_size <= 256:
        raise SessionError("pin phiên Devin không phải file ID hợp lệ")
    data = os.read(fd, 257)
    try:
        text = data.decode("utf-8", "strict").strip()
    except UnicodeDecodeError as e:
        raise SessionError("pin phiên Devin không đọc được") from e
    if not _VALID.fullmatch(text):
        raise SessionError("pin phiên Devin chứa ID không hợp lệ")
    return text


def _read_pin(root: Path) -> str | None:
    marker = root / PIN
    try:
        fd = _open_pin(marker)
    except FileNotFoundError:
        return None
    try:
        return _pin_id(fd)
    finally:
        os.close(fd)


@dataclass
class DevinSession:
    worktree: Path
    session_id: str

    @property
    def binding_key(self) -> str:
        """Khoá nhận diện nội bộ của cặp worktree+phiên; không lộ ID/đường dẫn."""
        return hashlib.sha256(
            os.fsencode(self.worktree) + b"\0"
            + self.session_id.encode("ascii")).hexdigest()

    def argv(self, binary: str) -> list[str]:
        """Argv chạy phiên đã ghim với chính sách text-only cố định."""
        policy = paths._root() / "config" / "text-only-devin.json"
        if not policy.is_file() or policy.is_symlink():
            raise SessionError(
                "thiếu file chính sách text-only cho phiên Devin")
        return [
            binary,
            "--config", str(policy),
            "--process-model", "in-process",
            "--sandbox",
            "--permission-mode", "auto",
            "--respect-workspace-trust", "false",
            "--resume", self.session_id,
        ]

    @contextmanager
    def lease(self):
        """Khoá phiên trong suốt một lượt prompt; bận -> SessionError.

        Chỉ xếp hàng lời gọi của Xưởng; không khoá người dùng Devin Desktop.
        """
        try:
            import fcntl
            lock_ex, lock_nb = fcntl.LOCK_EX, fcntl.LOCK_NB
        except (ImportError, AttributeError) as e:  # fail closed
            raise SessionError(
                "hệ điều hành không hỗ trợ khoá phiên (fcntl)") from e
        try:
            fd = _open_pin(self.worktree / PIN)
        except FileNotFoundError as e:
            raise SessionError("không có pin phiên Devin để khoá") from e
        try:
            try:
                fcntl.flock(fd, lock_ex | lock_nb)
            except OSError as e:
                raise SessionError(
                    "Phiên Devin đang bận; không mở phiên khác.") from e
            if _pin_id(fd) != self.session_id:
                raise SessionError("pin phiên Devin không khớp phiên này")
            yield self
        finally:
            os.close(fd)


def _git_linked_worktree(root: Path) -> None:
    """Chỉ chấp nhận gốc worktree liên kết (git-dir != git-common-dir)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute",
             "--show-toplevel", "--git-dir", "--git-common-dir"],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise SessionError("thư mục không phải Git worktree") from e
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) != 3:
        raise SessionError("không đọc được cấu trúc Git worktree")
    try:
        top = Path(lines[0]).resolve()
        git_dir = Path(lines[1]).resolve()
        common = Path(lines[2]).resolve()
    except (OSError, ValueError, RuntimeError) as e:
        raise SessionError("đường dẫn Git không hợp lệ") from e
    if top != root:
        raise SessionError(
            "chỉ chạy Devin tại gốc worktree, không phải thư mục con")
    if git_dir == common:
        raise SessionError(
            "chỉ chạy Devin trong worktree liên kết, không phải checkout chính")


def _list_sessions(binary: str, root: Path) -> list[str]:
    """ID phiên có working_directory đúng bằng gốc worktree đã resolve.

    Bản ghi hỏng làm fail closed — không được lặng biến worktree nhiều ứng
    viên thành một kết quả.
    """
    try:
        proc = subprocess.run(
            [binary, "list", "--format", "json",
             "--process-model", "in-process"],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=10)
    except FileNotFoundError as e:
        raise SessionError("không tìm thấy lệnh Devin") from e
    except UnicodeError as e:
        raise SessionError("danh sách phiên Devin có ký tự không hợp lệ") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise SessionError("không đọc được danh sách phiên Devin") from e
    if proc.returncode != 0:
        raise SessionError("lệnh đọc danh sách phiên Devin thất bại")
    try:
        data = json.loads(proc.stdout)
    except ValueError as e:
        raise SessionError("danh sách phiên Devin trả về JSON lỗi") from e
    if not isinstance(data, list):
        raise SessionError("danh sách phiên Devin sai định dạng")
    ids: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            raise SessionError("danh sách phiên Devin sai định dạng")
        sid = item.get("id")
        wd = item.get("working_directory")
        if not isinstance(sid, str) or not isinstance(wd, str):
            raise SessionError("bản ghi phiên Devin thiếu trường bắt buộc")
        try:
            wd_path = Path(wd)
            same_dir = (wd_path.is_absolute()
                        and wd_path.resolve() == root)
        except (ValueError, TypeError, OSError, RuntimeError) as e:
            raise SessionError(
                "bản ghi phiên Devin có đường dẫn hỏng") from e
        if not wd_path.is_absolute():
            raise SessionError(
                "bản ghi phiên Devin có đường dẫn không tuyệt đối")
        if not same_dir:
            continue                    # phiên rõ ràng ở thư mục khác
        if not _VALID.fullmatch(sid):
            raise SessionError(
                "bản ghi phiên của worktree có ID không hợp lệ")
        ids.append(sid)
    return ids


def resolve_session(binary: str, worktree: str | None,
                    *, pin: bool) -> DevinSession:
    """Phiên Devin duy nhất của worktree; pin=True tạo marker lần đầu.

    Fail closed: thiếu CLI, JSON/schema sai, không phải worktree liên kết,
    pin cũ không còn phiên, 0 hoặc nhiều ứng viên — đều SessionError,
    không launch nào được tạo ra. pin=False không bao giờ ghi marker.
    """
    try:
        if worktree is None:
            root = paths._root().resolve()
        else:
            p = Path(worktree).expanduser()
            if not p.is_absolute():
                raise SessionError(
                    "devin_worktree phải là đường dẫn tuyệt đối")
            root = p.resolve()
    except SessionError:
        raise
    except (ValueError, TypeError, OSError, RuntimeError) as e:
        raise SessionError("đường dẫn worktree cấu hình không hợp lệ") from e
    if not root.is_dir():
        raise SessionError("không có thư mục worktree cấu hình")
    _git_linked_worktree(root)
    ids = _list_sessions(binary, root)
    pinned = _read_pin(root)
    if pinned is not None:
        if pinned not in ids:
            raise SessionError(
                "pin phiên Devin đã cũ — không khớp phiên nào hiện có")
        return DevinSession(root, pinned)
    if not ids:
        raise SessionError(
            "chưa có phiên Devin nào trong worktree — không tự tạo chat")
    if len(ids) > 1:
        raise SessionError(
            "nhiều phiên Devin trong worktree — ghim tay đúng một ID")
    sid = ids[0]
    if not pin:
        return DevinSession(root, sid)
    marker = root / PIN
    try:
        fd = os.open(marker,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600)
    except FileExistsError:
        winner = _read_pin(root)
        if winner == sid:
            return DevinSession(root, sid)
        raise SessionError("pin phiên Devin vừa đổi — chưa ghi lại")
    except (AttributeError, OSError) as e:
        raise SessionError("không ghi được pin phiên Devin") from e
    try:
        os.write(fd, (sid + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return DevinSession(root, sid)
