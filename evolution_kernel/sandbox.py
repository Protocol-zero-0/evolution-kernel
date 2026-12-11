"""Process-level sandbox for the executor role.

The kernel already relies on a git worktree to isolate experimental commits and
a post-hoc ``scope`` check to keep ``evolution/accepted`` from advancing on
out-of-bounds writes. Neither of those stops an executor *process* from
writing to ``/tmp``, ``~/.ssh``, or anywhere else on disk during a round.

This module fills that gap with two backends:

- ``firejail`` wraps the executor's argv with a local sandbox launcher that
  mounts the rest of the filesystem read-only and grants writable access
  only to the worktree and the run-specific ledger directory.
- ``floo`` runs the executor in a remote Floo sandbox (an isolated
  micro-VM) instead of on this machine. A remote sandbox cannot be an argv
  wrap, so this backend is an execution path: the worktree and writable
  ledger directory are copied in, the command runs there, and both trees
  are copied back (including deletions) so the governor's commit/scope
  logic sees exactly what the executor changed. It needs the optional
  ``floo-sandbox`` package (``pip install floo-sandbox``) and a Floo API
  key in ``FLOO_KEY`` (or ``FLOO_API_KEY``, the name the SDK reads).
  ``extra_args`` names host environment variables to forward into the
  sandbox (for example an LLM API key the executor needs); nothing else
  from the host environment is sent.

Design constraints honored here:

- Pure stdlib — no new third-party dependency added to the kernel. The
  Floo SDK is imported lazily, only when that backend is selected.
- The firejail wrapper is a single pure function that produces a new argv
  list; the governor is the only caller, and it remains responsible for
  spawning the process and surfacing stderr.
- When ``SandboxConfig.enabled`` is ``False`` the input argv is returned
  unchanged, so disabling the sandbox is bit-for-bit identical to the v0.3
  behavior.
"""

from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence


SUPPORTED_BACKENDS = ("firejail", "floo")

# Remote layout inside a Floo sandbox.
_REMOTE_WORKTREE = "/workspace/worktree"
_REMOTE_WRITABLE = "/workspace/writable-{index}"


@dataclass(frozen=True)
class SandboxConfig:
    """Configuration controlling how (if at all) the executor is sandboxed."""

    enabled: bool = False
    backend: str = "firejail"
    extra_args: tuple[str, ...] = field(default_factory=tuple)


class SandboxError(RuntimeError):
    """Raised when the requested sandbox backend cannot be used."""


def wrap_argv(
    argv: Sequence[str],
    *,
    worktree: Path | str,
    writable: Iterable[Path | str] = (),
    config: SandboxConfig | None = None,
) -> list[str]:
    """Return ``argv`` wrapped by the configured sandbox launcher.

    When ``config`` is ``None`` or ``config.enabled`` is false, the original
    argv is returned as a plain ``list``. When enabled, the launcher mounts
    the entire filesystem read-only and re-mounts ``worktree`` plus every
    path in ``writable`` as read-write. Any additional ``extra_args``
    declared in the config are appended to the launcher flags before the
    ``--`` separator.
    """
    if config is None or not config.enabled:
        return list(argv)
    if config.backend not in SUPPORTED_BACKENDS:
        raise SandboxError(
            f"unsupported sandbox backend: {config.backend!r}; "
            f"supported: {', '.join(SUPPORTED_BACKENDS)}"
        )
    if config.backend == "firejail":
        return _firejail_wrap(argv, worktree, writable, config.extra_args)
    if config.backend == "floo":
        raise SandboxError(
            "the 'floo' backend runs the executor remotely and cannot wrap "
            "argv; the governor must call run_remote() for it"
        )
    # Defensive: SUPPORTED_BACKENDS gate above keeps this unreachable.
    raise SandboxError(f"backend not implemented: {config.backend!r}")


def _firejail_wrap(
    argv: Sequence[str],
    worktree: Path | str,
    writable: Iterable[Path | str],
    extra_args: Sequence[str],
) -> list[str]:
    worktree_abs = str(Path(worktree).resolve())
    prefix: list[str] = [
        "firejail",
        "--quiet",
        "--noprofile",
        "--read-only=/",
        f"--read-write={worktree_abs}",
    ]
    seen = {worktree_abs}
    for w in writable:
        abs_path = str(Path(w).resolve())
        if abs_path in seen:
            continue
        seen.add(abs_path)
        prefix.append(f"--read-write={abs_path}")
    prefix.extend(extra_args)
    prefix.append("--")
    prefix.extend(argv)
    return prefix


@dataclass(frozen=True)
class RemoteResult:
    """Outcome of a role command run in a remote sandbox."""

    returncode: int
    stdout: str
    stderr: str


def run_remote(
    argv: Sequence[str],
    *,
    worktree: Path | str,
    writable: Iterable[Path | str] = (),
    config: SandboxConfig,
) -> RemoteResult:
    """Run ``argv`` in a Floo sandbox and sync the trees back.

    The worktree is copied to ``/workspace/worktree`` and each ``writable``
    directory to ``/workspace/writable-<n>``; argv tokens pointing inside
    those local trees are rewritten to the remote paths, and a local
    ``python``/``python3`` interpreter path becomes ``python3`` in the
    sandbox image. Any other absolute executable must exist in the image
    (Debian slim). After the command exits, both trees are copied back,
    applying edits, new files, and deletions, even on a non-zero exit.
    """
    if config.backend != "floo":
        raise SandboxError(f"run_remote requires the 'floo' backend, got {config.backend!r}")
    try:
        import floo_sandbox
    except ImportError as exc:
        raise SandboxError(
            "the 'floo' backend needs the floo-sandbox package: "
            "pip install floo-sandbox"
        ) from exc
    if not os.environ.get("FLOO_API_KEY") and os.environ.get("FLOO_KEY"):
        os.environ["FLOO_API_KEY"] = os.environ["FLOO_KEY"]
    if not os.environ.get("FLOO_API_KEY"):
        raise SandboxError("the 'floo' backend needs FLOO_KEY (a Floo API key) in the environment")
    forwarded: dict[str, str] = {}
    for name in config.extra_args:
        if name not in os.environ:
            raise SandboxError(
                f"sandbox.extra_args names {name!r} to forward into the Floo "
                "sandbox, but it is not set in the environment"
            )
        forwarded[name] = os.environ[name]

    worktree_path = Path(worktree).resolve()
    writable_paths = [Path(w).resolve() for w in writable]
    remote_argv = _translate_argv(argv, worktree_path, writable_paths)

    app = floo_sandbox.App.lookup("evolution-kernel", create_if_missing=True)
    sandbox = floo_sandbox.Sandbox.create(
        app=app, image=floo_sandbox.Image.debian_slim(), timeout=3600
    )
    try:
        _upload_tree(sandbox, worktree_path, _REMOTE_WORKTREE)
        for index, path in enumerate(writable_paths):
            _upload_tree(sandbox, path, _REMOTE_WRITABLE.format(index=index))
        process = sandbox.exec(*remote_argv, workdir=_REMOTE_WORKTREE, env=forwarded or None)
        stdout = process.stdout.read()
        stderr = process.stderr.read()
        returncode = process.wait()
        _download_tree(sandbox, _REMOTE_WORKTREE, worktree_path)
        for index, path in enumerate(writable_paths):
            _download_tree(sandbox, _REMOTE_WRITABLE.format(index=index), path)
        return RemoteResult(returncode=returncode, stdout=stdout, stderr=stderr)
    finally:
        sandbox.terminate()


def _translate_argv(
    argv: Sequence[str], worktree: Path, writable: Sequence[Path]
) -> list[str]:
    roots = [(worktree, _REMOTE_WORKTREE)] + [
        (path, _REMOTE_WRITABLE.format(index=index))
        for index, path in enumerate(writable)
    ]
    translated: list[str] = []
    for token in argv:
        for local_root, remote_root in roots:
            if token == str(local_root):
                token = remote_root
                break
            prefix = str(local_root) + os.sep
            if token.startswith(prefix):
                token = remote_root + "/" + token[len(prefix):].replace(os.sep, "/")
                break
        translated.append(token)
    if translated and Path(translated[0]).name in ("python", "python3"):
        translated[0] = "python3"
    return translated


def _upload_tree(sandbox: Any, local_root: Path, remote_root: str) -> None:
    sandbox.filesystem.make_directory(remote_root)
    for path in sorted(local_root.rglob("*")):
        relative = path.relative_to(local_root)
        if ".git" in relative.parts or path.is_dir():
            continue
        if path.is_file():
            sandbox.filesystem.copy_from_local(
                path, posixpath.join(remote_root, relative.as_posix())
            )


def _download_tree(sandbox: Any, remote_root: str, local_root: Path) -> None:
    remote_files: dict[str, bytes] = {}

    def walk(remote_dir: str) -> None:
        for info in sandbox.filesystem.list_files(remote_dir):
            if info.is_dir():
                if info.name != ".git":
                    walk(info.path)
            elif info.is_file():
                relative = posixpath.relpath(info.path, remote_root)
                remote_files[relative] = sandbox.filesystem.read_bytes(info.path)

    walk(remote_root)
    for relative, data in remote_files.items():
        local_path = local_root / relative
        if not local_path.is_file() or local_path.read_bytes() != data:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(data)
    for path in sorted(local_root.rglob("*"), reverse=True):
        relative = path.relative_to(local_root)
        if ".git" in relative.parts:
            continue
        if path.is_file() and relative.as_posix() not in remote_files:
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
