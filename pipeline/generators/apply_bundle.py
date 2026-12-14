"""Safe preview and explicit apply helpers for generated DeployX bundles.

The preview path is read-only. Applying requires a preview token plus explicit
file selections. Existing files are never overwritten unless they are named in
the caller's separate overwrite_files approval list; overwritten files are
backed up under .deployx-backup/<preview-id>/.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any


PREVIEW_TTL_SECONDS = 30 * 60
MAX_PREVIEW_FILES = 100
MAX_FILE_BYTES = 1_000_000

ALLOWED_ROOT_FILES = {
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    "Jenkinsfile",
    "nginx.conf",
    ".env.example",
    ".gitignore",
    "Makefile",
    "DEPLOYMENT-README.md",
}
ALTERNATE_COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml")

ALLOWED_SCRIPT_FILES = {
    "scripts/validate.sh",
    "scripts/test.sh",
    "scripts/build.sh",
    "scripts/deploy.sh",
    "scripts/healthcheck.sh",
    "scripts/rollback.sh",
}

_PREVIEWS: dict[str, dict[str, Any]] = {}
_PREVIEWS_LOCK = threading.Lock()


def invalidate_previews(repository: str) -> None:
    """Invalidate outstanding approval tokens for one repository."""
    with _PREVIEWS_LOCK:
        stale = [
            key for key, value in _PREVIEWS.items()
            if value["repository"] == repository
        ]
        for key in stale:
            _PREVIEWS.pop(key, None)


class PreviewError(ValueError):
    """A safe, actionable preview/apply validation error."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise PreviewError("Invalid generated file path.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PreviewError("Generated file path is not safe.")
    normalized = path.as_posix()
    if normalized not in ALLOWED_ROOT_FILES and normalized not in ALLOWED_SCRIPT_FILES:
        raise PreviewError(f"Generated file is not approved for applying: {normalized}")
    return normalized


def _ensure_directory_without_symlinks(root: Path, relative_parent: PurePosixPath) -> Path:
    current = root
    for part in relative_parent.parts:
        current = current / part
        if current.is_symlink():
            raise PreviewError(f"Refusing to follow symbolic-link directory: {current}", 409)
        if current.exists() and not current.is_dir():
            raise PreviewError(f"Expected a directory at: {current}", 409)
    return current


def _merge_gitignore(existing_text: str, generated_text: str) -> str:
    """Add DeployX ignore rules without discarding repository-specific rules."""
    existing_lines = existing_text.splitlines()
    generated_lines = generated_text.splitlines()
    existing_set = {line for line in existing_lines if line.strip()}
    additions = [
        line for line in generated_lines
        if line.strip() and line not in existing_set
    ]
    if not additions:
        return existing_text

    merged_lines = list(existing_lines)
    if merged_lines and merged_lines[-1].strip():
        merged_lines.append("")
    merged_lines.append("# DeployX generated rules")
    merged_lines.extend(additions)
    return "\n".join(merged_lines) + "\n"


def _diff_display_lines(value: str) -> list[str]:
    """Normalize diff display line endings without changing applied file bytes."""
    return [line + "\n" for line in value.splitlines()]


def _read_generated_files(bundle_root: Path) -> dict[str, str]:
    if bundle_root.is_symlink() or not bundle_root.is_dir():
        raise PreviewError("Generated bundle directory is missing or unsafe.", 404)

    candidates = sorted(ALLOWED_ROOT_FILES | ALLOWED_SCRIPT_FILES)
    generated: dict[str, str] = {}
    for relative in candidates:
        source = bundle_root
        for part in PurePosixPath(relative).parts:
            source = source / part
            if source.is_symlink():
                raise PreviewError(f"Generated bundle contains a symbolic link: {relative}", 409)
        if not source.is_file():
            continue
        if source.stat().st_size > MAX_FILE_BYTES:
            raise PreviewError(f"Generated file is too large to preview: {relative}", 413)
        try:
            content = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PreviewError(f"Generated file cannot be read as UTF-8: {relative}") from exc

        if relative == "docker-compose.yml":
            content, substitutions = re.subn(
                r"(?m)^(\s*context:\s*)\./source\s*$",
                r"\1.",
                content,
            )
            if substitutions != 1:
                raise PreviewError(
                    "Generated Compose file must contain exactly one build context pointing to ./source."
                )
        elif relative == "Jenkinsfile":
            content, jenkins_dockerfile_checks = re.subn(
                r"(?m)^([ \t]*)test -f source/Dockerfile[ \t]*$",
                r"\1test -f .dockerignore",
                content,
            )
            content, jenkins_source_checks = re.subn(
                r"(?m)^[ \t]*test -d source[ \t]*\r?\n",
                "",
                content,
            )
            if jenkins_dockerfile_checks != 1 or jenkins_source_checks != 1:
                raise PreviewError(
                    "Generated Jenkinsfile does not match the expected source-snapshot preflight checks."
                )
        elif relative == "scripts/validate.sh":
            content, validate_dockerfile_checks = re.subn(
                r"(?m)^test -f source/Dockerfile$",
                "test -f .dockerignore",
                content,
            )
            if validate_dockerfile_checks != 1:
                raise PreviewError(
                    "Generated validation script does not match the expected source-snapshot check."
                )
        elif relative == "DEPLOYMENT-README.md":
            content = content.replace(
                "- `source/`: separate source snapshot used as the Docker build context.\n"
                "- `source/.dockerignore`: excludes secrets, caches and environment files from image build context.\n",
                "- Source files remain in the checked-out repository; the applied Compose file builds from the repository root.\n",
            )
        generated[relative] = content

    required = {"Dockerfile", "docker-compose.yml", "DEPLOYMENT-README.md"}
    missing = required.difference(generated)
    if missing:
        raise PreviewError(
            "Generated bundle is incomplete; missing: " + ", ".join(sorted(missing)),
            409,
        )
    if len(generated) > MAX_PREVIEW_FILES:
        raise PreviewError("Generated bundle contains too many files to preview.", 413)
    return generated


def create_preview(
    repository: str,
    project_path: str | Path,
    bundle_path: str | Path,
) -> dict[str, Any]:
    """Create a read-only preview for the generated files that can be applied."""
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repository):
        raise PreviewError("Invalid repository name.")

    root_input = Path(project_path)
    bundle_input = Path(bundle_path)
    if root_input.is_symlink():
        raise PreviewError("Repository checkout is a symbolic link.", 409)
    if bundle_input.is_symlink():
        raise PreviewError("Generated bundle path is unsafe.", 409)
    root = root_input.resolve()
    bundle = bundle_input.resolve()
    if not root.is_dir():
        raise PreviewError("Repository checkout is missing or unsafe.", 404)

    generated = _read_generated_files(bundle)
    file_entries: list[dict[str, Any]] = []
    snapshots: dict[str, dict[str, Any]] = {}
    alternate_compose_files = []
    for compose_name in ALTERNATE_COMPOSE_FILES:
        compose_path = root / compose_name
        if compose_path.is_symlink():
            raise PreviewError(
                f"Existing Compose configuration is a symbolic link: {compose_name}",
                409,
            )
        if compose_path.exists():
            alternate_compose_files.append(compose_name)

    for relative, proposed in sorted(generated.items()):
        safe_relative = _validate_relative_path(relative)
        posix_path = PurePosixPath(safe_relative)
        parent = _ensure_directory_without_symlinks(root, posix_path.parent)
        target = parent / posix_path.name
        if target.is_symlink():
            raise PreviewError(f"Refusing to inspect symbolic link: {safe_relative}", 409)

        if target.exists() and not target.is_file():
            raise PreviewError(f"Target path is not a regular file: {safe_relative}", 409)
        before_bytes = target.read_bytes() if target.is_file() else None
        proposed_bytes = proposed.encode("utf-8")
        merge_gitignore = False

        if before_bytes is not None:
            try:
                before_text = before_bytes.decode("utf-8")
            except UnicodeDecodeError:
                before_text = "[Existing file is binary or not UTF-8.]"

            before_hash = _sha256(before_bytes)
            if relative == ".gitignore" and before_text != "[Existing file is binary or not UTF-8.]":
                merged_text = _merge_gitignore(before_text, proposed)
                merge_gitignore = merged_text != before_text
                if merge_gitignore:
                    proposed = merged_text
                    proposed_bytes = proposed.encode("utf-8")
                else:
                    proposed_bytes = before_bytes

            if before_bytes == proposed_bytes:
                status = "unchanged"
            elif merge_gitignore:
                status = "merge"
            else:
                status = "conflict"

            diff = "".join(difflib.unified_diff(
                _diff_display_lines(before_text),
                _diff_display_lines(proposed),
                fromfile=f"existing/{safe_relative}",
                tofile=f"generated/{safe_relative}",
                n=3,
            ))
            if before_text and not before_text.endswith(("\n", "\r")):
                diff += "\\ No newline at end of existing file\n"
            if proposed and not proposed.endswith(("\n", "\r")):
                diff += "\\ No newline at end of generated file\n"
            if len(diff) > 20_000:
                diff = diff[:20_000] + "\n... diff truncated at 20 KB ...\n"
        else:
            before_hash = None
            status = "create"
            diff = ""

        reason = None
        if relative == "docker-compose.yml" and alternate_compose_files:
            status = "blocked"
            reason = (
                "Other Compose file(s) already exist: "
                + ", ".join(alternate_compose_files)
                + ". Resolve or rename those files, then create a fresh preview "
                "before applying docker-compose.yml."
            )

        snapshots[safe_relative] = {
            "content": proposed,
            "before_hash": before_hash,
            "status": status,
            "reason": reason,
        }
        content_preview = proposed
        content_truncated = len(content_preview) > 20_000
        if content_truncated:
            content_preview = content_preview[:20_000] + "\n... file preview truncated at 20 KB ...\n"
        file_entries.append({
            "path": safe_relative,
            "status": status,
            "diff": diff,
            "content_preview": content_preview,
            "content_truncated": content_truncated,
            "bytes": len(proposed_bytes),
            "recommended": status == "create",
            "reason": reason,
        })

    preview_id = uuid.uuid4().hex
    with _PREVIEWS_LOCK:
        now = time.time()
        expired = [
            key for key, value in _PREVIEWS.items()
            if value["expires_at"] <= now
        ]
        for key in expired:
            _PREVIEWS.pop(key, None)
        for key, value in list(_PREVIEWS.items()):
            if value["repository"] == repository:
                _PREVIEWS.pop(key, None)
        _PREVIEWS[preview_id] = {
            "repository": repository,
            "root": str(root),
            "files": snapshots,
            "created_at": now,
            "expires_at": now + PREVIEW_TTL_SECONDS,
        }

    counts = {
        status: sum(1 for item in file_entries if item["status"] == status)
        for status in ("create", "unchanged", "conflict", "merge", "blocked")
    }
    return {
        "status": "success",
        "preview_id": preview_id,
        "repository": repository,
        "expires_in_seconds": PREVIEW_TTL_SECONDS,
        "summary": counts,
        "files": file_entries,
        "apply_policy": (
            "New files can be selected for apply. Existing conflicting files require "
            "a separate explicit overwrite selection and are backed up before replacement."
        ),
        "source_directory_applied": False,
    }


def apply_preview(
    repository: str,
    preview_id: str,
    approved_files: list[str],
    overwrite_files: list[str] | None = None,
    project_path: str | Path | None = None,
) -> dict[str, Any]:
    """Apply only selected files after explicit approval, with backups and stale checks."""
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repository):
        raise PreviewError("Invalid repository name.")
    if not isinstance(preview_id, str) or not re.fullmatch(r"[a-f0-9]{32}", preview_id):
        raise PreviewError("A valid preview ID is required.")
    if not isinstance(approved_files, list) or not approved_files or len(approved_files) > MAX_PREVIEW_FILES:
        raise PreviewError("Select at least one generated file to apply.")
    if overwrite_files is None:
        overwrite_files = []
    if not isinstance(overwrite_files, list) or len(overwrite_files) > MAX_PREVIEW_FILES:
        raise PreviewError("Invalid overwrite approval list.")

    selected = [_validate_relative_path(item) for item in approved_files]
    overwrites = [_validate_relative_path(item) for item in overwrite_files]
    if len(selected) != len(set(selected)) or len(overwrites) != len(set(overwrites)):
        raise PreviewError("Duplicate file paths are not allowed.")
    if not set(overwrites).issubset(selected):
        raise PreviewError("Overwrite approvals must be a subset of selected files.")

    with _PREVIEWS_LOCK:
        snapshot = _PREVIEWS.get(preview_id)
        if snapshot is None:
            raise PreviewError("Preview expired or not found. Generate a new preview.", 409)
        if snapshot["expires_at"] <= time.time():
            _PREVIEWS.pop(preview_id, None)
            raise PreviewError("Preview expired. Generate a new preview.", 409)
        if snapshot["repository"] != repository:
            raise PreviewError("Preview does not belong to this repository.", 403)
        files = snapshot["files"]
        unknown = set(selected).difference(files)
        if unknown:
            raise PreviewError("Selected files were not part of this preview: " + ", ".join(sorted(unknown)))
        root = Path(snapshot["root"])
        if project_path is not None:
            supplied_root = Path(project_path)
            if supplied_root.is_symlink() or not supplied_root.is_dir():
                raise PreviewError("Repository checkout is missing or unsafe.", 409)
            if supplied_root.resolve() != root:
                raise PreviewError("Repository checkout changed after preview.", 409)

        backup_parent = root / ".deployx-backup"
        if backup_parent.is_symlink() or (backup_parent.exists() and not backup_parent.is_dir()):
            raise PreviewError("Backup directory is not a safe directory.", 409)
        backup_root = backup_parent / preview_id
        if backup_root.exists() or backup_root.is_symlink():
            raise PreviewError("Backup destination already exists; create a new preview.", 409)
        if snapshot.get("applying"):
            raise PreviewError("This preview is already being applied.", 409)

        planned: list[tuple[str, Path, bytes, bytes | None, bool, int]] = []
        for relative in selected:
            item = files[relative]
            before_hash = item["before_hash"]
            status = item["status"]
            if status == "blocked":
                raise PreviewError(item.get("reason") or f"Generated file is blocked: {relative}", 409)
            if status == "unchanged":
                continue
            if status == "conflict" and relative not in overwrites:
                raise PreviewError(
                    f"Existing file requires explicit overwrite approval: {relative}",
                    409,
                )
            path = PurePosixPath(relative)
            parent = _ensure_directory_without_symlinks(root, path.parent)
            target = parent / path.name
            if target.is_symlink():
                raise PreviewError(f"Refusing to replace symbolic link: {relative}", 409)

            if target.exists() and not target.is_file():
                raise PreviewError(f"Target path is not a regular file: {relative}", 409)
            current_bytes = target.read_bytes() if target.is_file() else None
            current_hash = _sha256(current_bytes) if current_bytes is not None else None
            if current_hash != before_hash:
                raise PreviewError(
                    f"Repository changed after preview; create a new preview for: {relative}",
                    409,
                )
            original_mode = stat.S_IMODE(target.stat().st_mode) if current_bytes is not None else 0o644
            planned.append((
                relative,
                target,
                item["content"].encode("utf-8"),
                current_bytes,
                status in {"conflict", "merge"},
                original_mode,
            ))
        snapshot["applying"] = True

    backups: list[str] = []
    backup_paths: dict[Path, Path] = {}
    written: list[tuple[Path, bytes | None, Path | None]] = []
    try:
        for relative, target, content, previous, is_overwrite, original_mode in planned:
            if is_overwrite and previous is not None:
                backup_parent = root / ".deployx-backup"
                if backup_parent.is_symlink() or (backup_parent.exists() and not backup_parent.is_dir()):
                    raise PreviewError("Backup directory changed during apply.", 409)
                if target.is_symlink() or not target.is_file() or target.read_bytes() != previous:
                    raise PreviewError(f"Repository changed during apply; create a new preview for: {relative}", 409)
                backup_path = backup_root.joinpath(*PurePosixPath(relative).parts)
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_path)
                if backup_path.read_bytes() != previous:
                    raise PreviewError(f"File changed while its backup was being created: {relative}", 409)
                backup_paths[target] = backup_path
                backups.append(str(backup_path.relative_to(root)).replace(os.sep, "/"))

        for relative, target, content, previous, is_overwrite, original_mode in planned:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.parent.is_symlink() or target.is_symlink():
                raise PreviewError(f"Target changed to a symbolic link during apply: {relative}", 409)
            if target.exists() and not target.is_file():
                raise PreviewError(f"Target path changed during apply: {relative}", 409)
            current_bytes = target.read_bytes() if target.is_file() else None
            if current_bytes != previous:
                raise PreviewError(f"Repository changed during apply; create a new preview for: {relative}", 409)
            fd, temporary_name = tempfile.mkstemp(
                prefix=".deployx-apply-",
                dir=str(target.parent),
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary_name, original_mode)
                os.replace(temporary_name, target)
            finally:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)
            written.append((target, previous, backup_paths.get(target)))

    except Exception:
        for target, previous, backup_path in reversed(written):
            try:
                if previous is None:
                    target.unlink(missing_ok=True)
                elif backup_path is not None and backup_path.is_file():
                    shutil.copy2(backup_path, target)
                else:
                    target.write_bytes(previous)
            except OSError:
                pass
        with _PREVIEWS_LOCK:
            if preview_id in _PREVIEWS:
                _PREVIEWS[preview_id]["applying"] = False
        raise

    with _PREVIEWS_LOCK:
        _PREVIEWS.pop(preview_id, None)

    applied_paths = [relative for relative, *_ in planned]
    unchanged_paths = [
        relative for relative in selected
        if files[relative]["status"] == "unchanged"
    ]
    return {
        "status": "success",
        "repository": repository,
        "applied_files": applied_paths,
        "unchanged_files": unchanged_paths,
        "backups": backups,
        "backup_directory": (
            str(Path(".deployx-backup") / preview_id).replace(os.sep, "/")
            if backups else None
        ),
        "source_directory_applied": False,
        "message": (
            f"Applied {len(applied_paths)} generated file(s). "
            f"Created {len(backups)} backup(s) before overwriting existing files."
        ),
    }
