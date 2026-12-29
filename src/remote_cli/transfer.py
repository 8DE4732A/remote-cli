"""File transfer engine for uploading and downloading files over remote-cli sessions."""

import hashlib
import io
import os
import tarfile
from pathlib import Path


def calculate_md5(data: bytes) -> str:
    """Calculates MD5 hex digest for given bytes."""
    return hashlib.md5(data).hexdigest()


def create_tar_gz_bytes(local_path: Path) -> tuple[bytes, bool]:
    """
    Creates a tar.gz archive in memory from a local file or directory.
    Returns (tar_gz_bytes, is_directory).
    """
    reject_links(local_path)
    local_path = local_path.resolve()
    if not local_path.exists():
        raise FileNotFoundError(f"Local path does not exist: {local_path}")

    is_dir = local_path.is_dir()
    bio = io.BytesIO()

    with tarfile.open(fileobj=bio, mode="w:gz") as tar:
        if is_dir:
            for root, dirs, files in os.walk(local_path):
                for directory in dirs:
                    reject_links(Path(root) / directory)
                for f in files:
                    full_p = Path(root) / f
                    reject_links(full_p)
                    rel_p = full_p.relative_to(local_path)
                    tar.add(str(full_p), arcname=str(rel_p))
        else:
            tar.add(str(local_path), arcname=local_path.name)

    return bio.getvalue(), is_dir


def extract_tar_gz_bytes(
    archive_bytes: bytes, dest_path: Path, single_file_name: str | None = None
) -> None:
    """Extracts a tar.gz archive to destination path.

    If destination is a file path and archive contains a single file without directory structure, writes directly to dest_path.
    """
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
        total = 0
        for i, m in enumerate(tar):
            total += m.size
            if (
                i > 10000
                or total > 256 * 1024**2
                or not (m.isfile() or m.isdir())
                or Path(m.name).is_absolute()
                or ".." in Path(m.name).parts
            ):
                raise ValueError("Unsafe archive")
            reject_links(dest_path / m.name)
        tar.extractall(dest_path, filter="data")


def reject_links(path):
    import sys

    for item in (path, *path.parents):
        if (
            sys.platform == "darwin"
            and item != path
            and item in (Path("/tmp"), Path("/var"))
            and item.lstat().st_uid == 0
            and item.resolve() == Path("/private") / item.name
        ):
            continue
        if item.is_symlink():
            raise ValueError("Symlinks unsupported")


class TransferManager:
    def __init__(self, client):
        self.client = client

    def upload(self, session_id, local_path, remote_path, progress_callback=None):
        self.copy(session_id, local_path, remote_path, True)

    def download(self, session_id, remote_path, local_path, progress_callback=None):
        self.copy(session_id, local_path, remote_path, False)

    def copy(self, sid, local, remote, upload):
        import re
        import shutil
        import subprocess
        import tempfile

        from .registry import channel
        from .utils import get_cm_socket_path

        info = self.client.work("transfer", target=sid)
        local = Path(local).absolute()
        reject_links(local)
        if (
            not remote
            or ".." in Path(remote).parts
            or not Path(remote).name
            or not re.fullmatch(r"[\w./ +@-]+", remote)
            or remote.startswith("-")
        ):
            raise ValueError("Unsafe remote path")

        def check(src):
            reject_links(src)
            if not src.is_file() and not src.is_dir():
                raise ValueError("Invalid source")
            if src.is_dir():
                for item in src.rglob("*"):
                    if item.is_symlink() or not (item.is_file() or item.is_dir()):
                        raise ValueError("Unsupported entry")

        if info.get("local"):
            src, dst = (local, Path(remote)) if upload else (Path(remote), local)
            check(src)
            reject_links(dst)
            if dst.is_dir():
                dst = dst / src.name
            reject_links(dst)
            if src.is_dir():
                if dst.resolve().is_relative_to(src.resolve()):
                    raise ValueError("Destination is inside source")
                shutil.copytree(src, dst)
            else:
                shutil.copyfile(src, dst)
            return
        cmd = ["scp", *channel(get_cm_socket_path(info["key"])), "-r", "--"]
        endpoint = info["target"] + ":" + remote
        if upload:
            check(local)
            subprocess.run([*cmd, str(local), endpoint], check=True, stdin=-3)
        else:
            if local.is_dir():
                local = local / Path(remote).name
            reject_links(local)
            with tempfile.TemporaryDirectory(dir=local.parent) as tmp:
                staged = Path(tmp) / "data"
                subprocess.run([*cmd, endpoint, str(staged)], check=True, stdin=-3)
                check(staged)
                if local.is_dir():
                    raise ValueError("Refusing directory overwrite")
                staged.replace(local)
