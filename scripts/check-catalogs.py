#!/usr/bin/env python3
"""Check that the Claude Code and Codex catalogs list the same plugins.

Each plugin appears once in each catalog, in the same order, from the same
GitHub repository. With --remote, also fetch each repository's plugin
manifests (Claude Code, Codex and Antigravity) and confirm their `name`,
`description` and `keywords` match the catalog entry. Every source
must belong to an owner in OWNERS, so a catalog edit cannot point a plugin at
a look-alike fork. Pass a repository root as the first argument to check
another copy of the catalogs (the tests do).

With CATALOG_API_TOKEN set, --remote authenticates GitHub API reads and
fetches manifests through that API. The token goes only to https://api.github.com.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OWNERS = {"finolabs"}  # GitHub owners whose repositories may be listed

args = [a for a in sys.argv[1:] if not a.startswith("--")]
root = Path(args[0]) if args else Path(__file__).resolve().parent.parent
claude = json.loads((root / ".claude-plugin/marketplace.json").read_text())
codex = json.loads((root / ".agents/plugins/marketplace.json").read_text())
problems = []


def repo_of_claude(entry):
    src = entry.get("source")
    return src.get("repo") if isinstance(src, dict) and src.get("source") == "github" else None


def repo_of_codex(entry):
    src = entry.get("source")
    url = src.get("url", "") if isinstance(src, dict) and src.get("source") == "url" else ""
    prefix, suffix = "https://github.com/", ".git"
    return url[len(prefix):-len(suffix)] if url.startswith(prefix) and url.endswith(suffix) else None


claude_names = [p["name"] for p in claude["plugins"]]
codex_names = [p["name"] for p in codex["plugins"]]
if claude["name"] != codex["name"]:
    problems.append(f"catalog names differ: {claude['name']!r} and {codex['name']!r}")
if claude_names != codex_names:
    problems.append(f"plugin lists differ: {claude_names} and {codex_names}")
if len(set(claude_names)) != len(claude_names):
    problems.append("a plugin is listed twice")
def source_problem(repo):
    """Why a catalog source may not be fetched, or None when it is a plain owner/repository in OWNERS."""
    if not repo or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in (".", ".."):
        return f"source {repo!r} is not a plain owner/repository"
    if repo.split("/")[0] not in OWNERS:
        return f"source owner {repo.split('/')[0]!r} is not in OWNERS"
    return None


for a, b in zip(claude["plugins"], codex["plugins"]):
    ra, rb = repo_of_claude(a), repo_of_codex(b)
    if not ra or ra != rb:
        problems.append(f"{a['name']!r}: sources differ or are not GitHub repositories ({ra!r}, {rb!r})")
    elif source_problem(ra):
        problems.append(f"{a['name']!r}: {source_problem(ra)}")
    # A Codex pin repeats the Claude pin, so the remote check of the Claude tag covers both catalogs.
    if isinstance(b.get("source"), dict) and "ref" in b["source"]:
        claude_ref = a["source"].get("ref") if isinstance(a.get("source"), dict) else None
        if b["source"]["ref"] != claude_ref:
            problems.append(f"{a['name']!r}: Codex ref {b['source']['ref']!r} differs from the Claude ref {claude_ref!r}")

for entry in claude["plugins"]:
    # Antigravity suggests 120-160 characters; one description serves every host and the README.
    description = entry.get("description", "")
    if not 120 <= len(description) <= 160:
        problems.append(f"{entry['name']!r}: description is {len(description)} characters, expected 120-160")
    if not entry.get("keywords"):
        problems.append(f"{entry['name']!r}: no keywords")

readme = root / "README.md"
if readme.exists():
    # The plugin table lists the catalog's plugins, in order, each linked to its repository.
    rows = re.findall(r"^\| \[([^\]]+)\]\(https://github\.com/([^)]+)\) \| (.*) \|$", readme.read_text(), re.M)
    if [name for name, _, _ in rows] != claude_names:
        problems.append(f"README table lists {[name for name, _, _ in rows]}, catalogs list {claude_names}")
    for (name, repo, description), entry in zip(rows, claude["plugins"]):
        if repo != repo_of_claude(entry):
            problems.append(f"README table links {name!r} to {repo!r}, catalog to {repo_of_claude(entry)!r}")
        if description != entry.get("description"):
            problems.append(f"{name!r}: README table description differs from the catalog entry")

if "--remote" in sys.argv:
    # CATALOG_RAW_BASE lets the tests read manifests from a directory laid out as <base>/<owner>/<repo>/HEAD/<path>.
    base = os.environ.get("CATALOG_RAW_BASE", "https://raw.githubusercontent.com")
    if not base.startswith(("https://", "file://")):
        sys.exit("CATALOG_RAW_BASE must start with https:// or file://")
    api_base = os.environ.get("CATALOG_API_BASE", "https://api.github.com")
    if not api_base.startswith(("https://", "file://")):
        sys.exit("CATALOG_API_BASE must start with https:// or file://")

    def is_github_api(url):
        parts = urllib.parse.urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() == "api.github.com"

    token = os.environ.get("CATALOG_API_TOKEN")
    use_contents_api = bool(token) and is_github_api(api_base)

    def fetch_json(url, *, accept=None):
        request = urllib.request.Request(url)
        if use_contents_api and is_github_api(request.full_url):
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        if accept:
            request.add_header("Accept", accept)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            error.close()
            raise

    def fetch_error(error):
        name = type(error).__name__
        if isinstance(error, urllib.error.HTTPError):
            name += f" {error.code}"
            if error.code == 429 or (error.headers and error.headers.get("x-ratelimit-remaining") == "0"):
                name += ", rate limit reached"
        return name

    def pinned_commit(repo, ref):
        if not isinstance(ref, str) or not ref or any(part in ("", ".", "..") for part in ref.split("/")):
            raise ValueError("invalid ref")
        api = f"{api_base}/repos/{repo}"
        tag = fetch_json(f"{api}/git/ref/tags/{urllib.parse.quote(ref, safe='')}")
        if tag["ref"] != f"refs/tags/{ref}":
            raise ValueError("not an exact tag")
        obj = tag["object"]
        seen = set()
        while obj["type"] == "tag":
            sha = obj["sha"]
            if not re.fullmatch(r"[0-9a-f]{6,40}", sha) or sha in seen:
                raise ValueError("invalid tag object")
            seen.add(sha)
            obj = fetch_json(f"{api}/git/tags/{sha}")["object"]
        sha = obj["sha"]
        if obj["type"] != "commit" or not re.fullmatch(r"[0-9a-f]{6,40}", sha):
            raise ValueError("invalid commit")
        # A file fixture stores repository metadata inside its repository directory.
        metadata_url = f"{api}/repository" if api_base.startswith("file://") else api
        branch = fetch_json(metadata_url)["default_branch"]
        if not isinstance(branch, str) or not branch:
            raise ValueError("invalid default branch")
        head = fetch_json(f"{api}/commits/{urllib.parse.quote(branch, safe='')}")["sha"]
        if not re.fullmatch(r"[0-9a-f]{6,40}", head):
            raise ValueError("invalid default branch head")
        comparison = fetch_json(f"{api}/compare/{sha}...{head}")
        if comparison["status"] not in ("ahead", "identical"):
            raise ValueError("commit is not on default branch")
        return sha

    for entry in claude["plugins"]:
        repo = repo_of_claude(entry)
        # Every Claude entry is guarded here, including ones past the shorter catalog that the zip above never saw.
        if source_problem(repo):
            continue
        ref = entry["source"].get("ref")
        revision = "HEAD"
        if "ref" in entry["source"]:
            try:
                revision = pinned_commit(repo, ref)
            except Exception as error:  # noqa: BLE001 - fail closed for invalid or inaccessible pins
                problems.append(f"{entry['name']!r}: cannot verify tag {ref!r} on the default branch ({fetch_error(error)})")
                continue
        for manifest in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", ".antigravity-plugin/plugin.json"):
            try:
                if use_contents_api:
                    url = f"{api_base}/repos/{repo}/contents/{manifest}?ref={revision}"
                    data = fetch_json(url, accept="application/vnd.github.raw+json")
                else:
                    data = fetch_json(f"{base}/{repo}/{revision}/{manifest}")
            except Exception as error:  # noqa: BLE001 - report any fetch or parse failure
                problems.append(f"{entry['name']!r}: cannot read {manifest} ({fetch_error(error)})")
                continue
            if not isinstance(data, dict):
                problems.append(f"{entry['name']!r}: {manifest} is not a JSON object")
                continue
            if data.get("name") != entry["name"]:
                problems.append(f"{entry['name']!r}: {manifest} names the plugin {data.get('name')!r}")
            for field in ("description", "keywords"):
                if data.get(field) != entry.get(field):
                    problems.append(f"{entry['name']!r}: {manifest} {field} differs from the catalog entry")

print("\n".join(problems) or f"catalogs ok ({len(claude_names)} plugins)")
sys.exit(1 if problems else 0)
