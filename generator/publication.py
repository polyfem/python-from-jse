"""Publish one validated generation, preserving the last good outputs on failure."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import shutil
import tempfile


@contextmanager
def _publish_lock():
    # Publishers can share individual output paths, even with different manifest dirs.
    path = Path(tempfile.gettempdir()) / "python-from-jse-publish.lock"
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def publish(staging, output_file, api_output_file, manifest_dir, builder_manifest=None):
    manifest_dir = Path(manifest_dir)
    builder_file = manifest_dir / "builder_api_manifest.json"
    outputs = [
        (staging / "class.py", Path(output_file)),
        (staging / "api.py", Path(api_output_file)),
        *((staging / name, manifest_dir / name) for name in (
            "schema_patch_report.json", "class_tree_manifest.json", "generated_api_manifest.json",
        )),
        (staging / "builder_api_manifest.json", Path(builder_manifest or builder_file)),
    ]
    for name in ("relationship_store.py", "handle_methods.py"):
        src = staging / name
        dst = manifest_dir / name
        if src.exists() or dst.exists():
            outputs.append((src if src.exists() else None, dst))
        # Generated imports resolve beside the API, including with a separate manifest directory.
        api_sibling = Path(api_output_file).with_name(name)
        if api_sibling.resolve() != dst.resolve():
            if src.is_file():
                outputs.append((src, api_sibling))
            elif api_sibling.is_file() and dst.is_file() and api_sibling.read_bytes() == dst.read_bytes():
                outputs.append((None, api_sibling))
    # An explicit manifest destination supersedes a previous default manifest.
    if builder_manifest and Path(builder_manifest).resolve() != builder_file.resolve():
        outputs.append((None, builder_file))
    with _publish_lock(), ExitStack() as stack:
        init_file = manifest_dir / "__init__.py"
        if not init_file.exists():
            outputs.append((staging / "__init__.py", init_file))
        targets = [dst.resolve() for _, dst in outputs]
        if len(set(targets)) != len(targets):
            raise ValueError("Output paths must be distinct")
        changes = []
        for src, dst in outputs:
            if src is not None and not src.exists():
                if src.name != "builder_api_manifest.json":
                    raise FileNotFoundError(src)
                src = None
            if src is None and not dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=dst.parent)))
            backup = None
            if dst.exists():
                if src and dst.read_bytes() == src.read_bytes():
                    continue
                backup = work / "old"
                shutil.copy2(dst, backup)
            new = None
            if src is not None:
                new = work / "new"
                shutil.copyfile(src, new)
                if dst.suffix == ".py" and backup:
                    previous = backup.stat()
                    current = new.stat()
                    if previous.st_size == current.st_size and int(previous.st_mtime) == int(current.st_mtime):
                        os.utime(new, (current.st_atime, int(previous.st_mtime) + 1))
            changes.append((dst, new, backup))
        applied = []
        try:
            for dst, new, backup in changes:
                if new is None:
                    dst.unlink()
                else:
                    new.replace(dst)
                applied.append((dst, backup))
        except BaseException:
            for dst, backup in reversed(applied):
                if backup is None:
                    dst.unlink()
                else:
                    backup.replace(dst)
            raise
