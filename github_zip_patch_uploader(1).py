#!/usr/bin/env python3
"""
GitHub ZIP / PATCH Uploader
- Uploads every file and subfolder from a ZIP to a GitHub repository root (or chosen folder).
- Can apply a .patch/.diff file to a temporary clone, then push the resulting project.
- Keeps existing repository files that are not part of the ZIP/patch.
- Token is requested privately and is never saved to disk.
Requires: Python 3.9+, requests. PATCH mode also requires Git installed.
"""

import getpass
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import requests

API = "https://api.github.com"
MAX_FILE_SIZE = 90 * 1024 * 1024  # GitHub Contents API practical per-file limit


def repo_name_from_url(url):
    url = url.strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    parsed = urlparse(url if "://" in url else "https://" + url)
    parts = [p for p in parsed.path.split("/") if p]
    if parsed.hostname not in ("github.com", "www.github.com") or len(parts) < 2:
        raise ValueError("Use a GitHub URL like https://github.com/OWNER/REPO")
    return parts[0], parts[1]


def api_request(method, url, token, **kwargs):
    headers = kwargs.pop("headers", {})
    headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    response = requests.request(method, url, headers=headers, timeout=60, **kwargs)
    if not response.ok:
        try:
            detail = response.json().get("message", response.text)
        except Exception:
            detail = response.text
        raise RuntimeError(f"GitHub API {response.status_code}: {detail}")
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def safe_extract_zip(zip_path, destination):
    root = Path(destination).resolve()
    count = 0
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Normalize ZIP paths and reject absolute paths / traversal.
            raw = info.filename.replace("\\", "/")
            rel = PurePosixPath(raw)
            if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
                raise ValueError(f"Unsafe path inside ZIP: {info.filename}")
            target = (root / Path(*rel.parts)).resolve()
            if root not in target.parents:
                raise ValueError(f"Unsafe path inside ZIP: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            count += 1
    return count


def upload_tree(owner, repo, token, source_dir, destination=""):
    source = Path(source_dir)
    files = [p for p in source.rglob("*") if p.is_file() and ".git" not in p.parts]
    if not files:
        raise ValueError("No files found to upload.")
    if len(files) > 500:
        raise ValueError("This simple uploader supports up to 500 files per commit.")
    base = destination.strip("/")
    if base and any(part in ("..", ".") for part in base.split("/")):
        raise ValueError("Invalid destination folder.")

    repo_api = f"{API}/repos/{owner}/{repo}"
    repo_info = api_request("GET", repo_api, token)
    branch = repo_info.get("default_branch") or "main"

    ref = api_request("GET", f"{repo_api}/git/ref/heads/{branch}", token)
    parent_sha = ref["object"]["sha"]
    parent_commit = api_request("GET", f"{repo_api}/git/commits/{parent_sha}", token)
    base_tree = parent_commit["tree"]["sha"]

    tree_items = []
    for file_path in files:
        rel = file_path.relative_to(source).as_posix()
        repo_path = f"{base}/{rel}" if base else rel
        size = file_path.stat().st_size
        if size > MAX_FILE_SIZE:
            raise ValueError(f"{rel} is too large for this uploader (over 90 MB).")
        import base64
        blob = api_request(
            "POST", f"{repo_api}/git/blobs", token,
            json={"content": base64.b64encode(file_path.read_bytes()).decode("ascii"),
                  "encoding": "base64"}
        )
        tree_items.append({
            "path": repo_path,
            "mode": "100644",
            "type": "blob",
            "sha": blob["sha"],
        })
        print(f"Prepared: {repo_path}")

    tree = api_request(
        "POST", f"{repo_api}/git/trees", token,
        json={"base_tree": base_tree, "tree": tree_items}
    )
    commit = api_request(
        "POST", f"{repo_api}/git/commits", token,
        json={
            "message": "Upload project files",
            "tree": tree["sha"],
            "parents": [parent_sha],
        }
    )
    api_request(
        "PATCH", f"{repo_api}/git/refs/heads/{branch}", token,
        json={"sha": commit["sha"], "force": False}
    )
    print(f"\nSuccess! Uploaded {len(tree_items)} files to {owner}/{repo} ({branch}).")
    print(f"Repository: https://github.com/{owner}/{repo}")


def apply_patch_and_push(owner, repo, token, patch_path, destination=""):
    if not shutil.which("git"):
        raise RuntimeError("Git must be installed to apply .patch/.diff files.")
    with tempfile.TemporaryDirectory(prefix="gh_uploader_") as tmp:
        clone_dir = Path(tmp) / "repo"
        # Use token only in the temporary clone URL; do not print it.
        clone_url = f"https://x-access-token:{token}@github.com/{owner}/{repo}.git"
        subprocess.run(["git", "clone", "--depth", "1", clone_url, str(clone_dir)],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(clone_dir), "apply", "--check", str(Path(patch_path).resolve())],
                       check=True)
        subprocess.run(["git", "-C", str(clone_dir), "apply", str(Path(patch_path).resolve())],
                       check=True)
        upload_tree(owner, repo, token, clone_dir, destination)


def main():
    print("=" * 58)
    print("        GITHUB FULL PROJECT ZIP / PATCH UPLOADER")
    print("=" * 58)
    repo_url = input("GitHub repository URL: ").strip()
    owner, repo = repo_name_from_url(repo_url)
    token = getpass.getpass("GitHub token (input hidden): ").strip()
    if not token:
        raise ValueError("Token cannot be empty.")

    print("\n1) Full project ZIP\n2) Git patch (.patch / .diff)")
    mode = input("Choose 1 or 2: ").strip()
    source_path = Path(input("Full file path: ").strip().strip('"')).expanduser()
    if not source_path.is_file():
        raise FileNotFoundError(f"File not found: {source_path}")

    destination = input("Destination folder (blank = repository root): ").strip().strip("/")
    if mode == "1":
        if not zipfile.is_zipfile(source_path):
            raise ValueError("Selected file is not a valid ZIP archive.")
        with tempfile.TemporaryDirectory(prefix="gh_zip_") as tmp:
            extracted = Path(tmp) / "project"
            extracted.mkdir()
            count = safe_extract_zip(source_path, extracted)
            print(f"Extracted {count} files. Preparing GitHub commit...")
            upload_tree(owner, repo, token, extracted, destination)
    elif mode == "2":
        apply_patch_and_push(owner, repo, token, source_path, destination)
    else:
        raise ValueError("Choose 1 or 2.")
    print("Finished. You can check the repository link in your browser.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
    except Exception as exc:
        print(f"\nERROR: {exc}")
        print("No token is stored by this script. Check the URL, permissions, and file path.")
