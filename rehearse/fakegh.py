#!/usr/bin/env python3
"""fakegh.py: a stand-in for github.com, api.github.com and raw.githubusercontent.com, for the
lifecycle rehearsal only. Standard library plus the `git` command.

    fakegh.py init    --state DIR --repo OWNER/REPO=/path/to/bare.git ... [--upstream HOST=IP ...]
    fakegh.py serve   --state DIR --cert CERT --key KEY [--port 443]
    fakegh.py release --state DIR OWNER/REPO TAG [--draft] [--prerelease] [--not-latest] [--after-script-lookup]
    fakegh.py unrelease --state DIR OWNER/REPO TAG
    fakegh.py gone    --state DIR OWNER/REPO yes|no
    fakegh.py count   --state DIR OWNER/REPO [--since N]      requests for a repo (all hosts)
    fakegh.py pushes  --state DIR                             receive-pack attempts, one per line

Inside a rehearsal container the three host names resolve to 127.0.0.1 (podman --add-host) and
a throwaway CA, trusted only by the rehearsal image, signs this server's certificate. Nothing in
Hermes is patched or redirected: the code under test talks to "GitHub" exactly as on a device.

What is served for the repositories named at `init` (everything else is relayed unchanged to the
real host, so toolchain downloads such as github.com/astral-sh/uv/releases still work):

  api.github.com/repos/O/R                       repository object
  api.github.com/repos/O/R/releases/latest       the release marked latest (never a draft or a
                                                 prerelease), else 404
  api.github.com/repos/O/R/releases/tags/T       a published release (drafts are invisible), else 404
  api.github.com/repos/O/R/releases              published releases, newest first, paginated
  api.github.com/repos/O/R/commits/REF           commit JSON, or the bare SHA for
                                                 Accept: application/vnd.github.sha; 422 if unknown
  api.github.com/repos/O/R/compare/A...B         status, ahead_by, behind_by, commits
  api.github.com/repos/O/R/git/trees/SHA         one tree level
  api.github.com/rate_limit                      a generous quota
  github.com/O/R(.git)/info/refs, git-upload-pack   git smart HTTP via `git http-backend`
  github.com/O/R(.git)/git-receive-pack          refused (401), and logged as a push attempt
  github.com/O/R/releases/latest                 302 to /O/R/releases/tag/<latest>, else 404
  github.com/O/R/releases/tag/T                  200 for a published release, else 404
  raw.githubusercontent.com/O/R/REF/PATH         `git show REF:PATH`

A repository marked gone answers like a deleted GitHub repository: 404 on the API, the website
and raw; 401 with a Basic challenge on git smart HTTP. Every request is logged to
DIR/requests.jsonl (host, method, path, status, repository).
"""
from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

HOSTS = ("github.com", "api.github.com", "raw.githubusercontent.com")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length", "host"}
STATE_DIR: Path = Path(".")
_log_lock = threading.Lock()


# ------------------------------------------------------------------ state ----

def state_file() -> Path:
    return STATE_DIR / "state.json"


def load_state() -> dict:
    with open(state_file(), encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        return json.load(handle)


def update_state(change) -> dict:
    path = state_file()
    with open(path, "r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        state = json.load(handle)
        change(state)
        handle.seek(0)
        handle.truncate()
        json.dump(state, handle, indent=1)
    return state


def find_repo(state: dict, owner: str, name: str):
    """(canonical name, entry) of a served repository; GitHub names are case-insensitive."""
    if name.endswith(".git"):
        name = name[:-4]
    wanted = f"{owner}/{name}".lower()
    for full, entry in state["repos"].items():
        if full.lower() == wanted:
            return full, entry
    return None, None


def published(release: dict) -> bool:
    return not release.get("draft") and not release.get("prerelease")


def latest_release(entry: dict):
    releases = entry.get("releases") or []
    marked = next((r for r in releases if r["tag"] == entry.get("latest") and published(r)), None)
    if marked:
        return marked
    candidates = [r for r in releases if published(r)]
    return max(candidates, key=lambda r: r["created"]) if candidates else None


# -------------------------------------------------------------------- git ----

def git(repo: str, *args: str, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=text, timeout=120,
                          stdin=subprocess.DEVNULL)


def resolve(repo: str, ref: str) -> str | None:
    for candidate in (f"refs/tags/{ref}", f"refs/heads/{ref}", ref):
        result = git(repo, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return None


def iso(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def commit_json(full: str, repo: str, sha: str) -> dict:
    fields = git(repo, "show", "-s", "--format=%an%x00%ae%x00%at%x00%cn%x00%ce%x00%ct%x00%T%x00%P%x00%B", sha).stdout
    an, ae, at, cn, ce, ct, tree, parents, message = (fields.split("\x00", 8) + [""] * 9)[:9]
    return {
        "sha": sha, "node_id": "", "url": f"https://api.github.com/repos/{full}/commits/{sha}",
        "html_url": f"https://github.com/{full}/commit/{sha}",
        "commit": {"author": {"name": an, "email": ae, "date": iso(int(at or 0))},
                   "committer": {"name": cn, "email": ce, "date": iso(int(ct or 0))},
                   "message": message.rstrip("\n"), "tree": {"sha": tree}},
        "parents": [{"sha": p} for p in parents.split()],
    }


def release_json(full: str, entry: dict, release: dict) -> dict:
    target = resolve(entry["path"], release["tag"]) or ""
    created = iso(release["created"])
    return {
        "url": f"https://api.github.com/repos/{full}/releases/{release['id']}",
        "html_url": f"https://github.com/{full}/releases/tag/{release['tag']}",
        "id": release["id"], "node_id": "", "tag_name": release["tag"], "target_commitish": target,
        "name": release["tag"], "draft": bool(release.get("draft")),
        "prerelease": bool(release.get("prerelease")), "immutable": False,
        "created_at": created, "published_at": None if release.get("draft") else created,
        "assets": [], "tarball_url": f"https://api.github.com/repos/{full}/tarball/{release['tag']}",
        "zipball_url": f"https://api.github.com/repos/{full}/zipball/{release['tag']}",
        "body": "rehearsal release", "author": {"login": full.split("/")[0]},
    }


# ----------------------------------------------------------------- server ----

class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to the REAL host: connect to a fixed address (the name resolves to us), verify by name."""

    def __init__(self, host: str, address: str, **kwargs):
        super().__init__(host, **kwargs)
        self._address = address

    def connect(self):
        sock = socket.create_connection((self._address, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    context: ssl.SSLContext

    def get_request(self):
        sock, address = self.socket.accept()
        # The handshake happens in the handler's thread, so a slow client never blocks accept().
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address


class Handler(BaseHTTPRequestHandler):
    git_slots = threading.BoundedSemaphore(4)
    # Serialize hosted Git workers. A second connection is normal during a
    # partial clone: wait for capacity instead of failing it immediately.
    hosted_git_slot = threading.BoundedSemaphore(1)
    protocol_version = "HTTP/1.1"
    server_version = "fakegh/1"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(120)
            self.connection.do_handshake()
        except (ssl.SSLError, OSError):
            self.close_connection = True
            raise

    def log_message(self, *_args):
        pass

    # -- plumbing --

    def _record(self, status: int, repo: str | None, **extra):
        entry = {"t": round(time.time(), 3), "host": self.host, "method": self.command, "path": self.path,
                 "status": status, "repo": repo, **extra}
        with _log_lock, open(STATE_DIR / "requests.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def _body(self) -> bytes:
        # Upload-pack requests contain negotiation packets, never packfiles.
        # Reject oversized requests before allocating in waiting HTTP threads.
        limit = 16 * 1024 * 1024 if os.environ.get("HQ_SIM_HOSTED") == "1" else None
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = bytearray()
            while True:
                size = int(self.rfile.readline(8192).split(b";")[0].strip(), 16)
                if size < 0 or (limit is not None and len(data) + size > limit):
                    raise OverflowError("request too large")
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return bytes(data)
                data += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or (limit is not None and length > limit):
            raise OverflowError("request too large")
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes | str = b"", ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None, repo: str | None = None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if self.host == "api.github.com":
            self.send_header("X-RateLimit-Limit", "5000")
            self.send_header("X-RateLimit-Remaining", "4999")
            self.send_header("X-RateLimit-Reset", str(int(time.time()) + 3600))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self._record(status, repo)

    def _json(self, status: int, payload, repo: str | None = None):
        self._send(status, json.dumps(payload, indent=1), repo=repo)

    def _not_found(self, repo: str | None = None):
        if self.host == "api.github.com":
            self._json(404, {"message": "Not Found", "documentation_url": "https://docs.github.com/rest",
                             "status": "404"}, repo)
        else:
            self._send(404, "Not Found", "text/plain; charset=utf-8", repo=repo)

    def _chunk(self, data: bytes):
        if data:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    # -- dispatch --

    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_POST(self):
        self._route()

    def _route(self):
        self.host = (self.headers.get("Host") or "").split(":")[0].lower()
        try:
            body = self._body() if self.command == "POST" else b""
        except (OverflowError, ValueError) as error:
            self.close_connection = True
            return self._send(413 if isinstance(error, OverflowError) else 400, "invalid request body", "text/plain",
                              {"Connection": "close"})
        try:
            state = load_state()
            path, _, query = self.path.partition("?")
            parts = [unquote(p) for p in path.split("/") if p]
            if self.host == "api.github.com":
                self._api(state, parts, parse_qs(query), body)
            elif self.host == "github.com":
                self._web(state, parts, query, body)
            elif self.host == "raw.githubusercontent.com":
                self._raw(state, parts, body)
            else:
                self._send(421, "misdirected", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as error:  # report, never kill the server
            try:
                self._send(500, f"fakegh error: {type(error).__name__}: {error}", "text/plain")
            except OSError:
                self.close_connection = True

    def _api(self, state, parts, query, body):
        if parts == ["rate_limit"]:
            reset = int(time.time()) + 3600
            core = {"limit": 5000, "remaining": 4999, "reset": reset, "used": 1}
            return self._json(200, {"resources": {"core": core}, "rate": core})
        if len(parts) < 3 or parts[0] != "repos":
            return self._proxy(body)
        full, entry = find_repo(state, parts[1], parts[2])
        if entry is None:
            return self._proxy(body)
        if entry.get("gone"):
            return self._not_found(full)
        repo, rest = entry["path"], parts[3:]
        if not rest:
            return self._json(200, {"full_name": full, "name": full.split("/")[1], "private": False,
                                    "fork": False, "default_branch": git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
                                    "html_url": f"https://github.com/{full}"}, full)
        if rest == ["releases", "latest"]:
            release = latest_release(entry)
            if entry.get("promote") and (self.headers.get("User-Agent") or "").startswith("curl/"):
                # Answer this lookup with the old latest, then publish the pending release: what a
                # device script sees when a release is promoted while it runs.
                promote = entry["promote"]
                update_state(lambda st: apply_promotion(st, full, promote["tag"]))
            return self._json(200, release_json(full, entry, release), full) if release else self._not_found(full)
        if len(rest) == 3 and rest[:2] == ["releases", "tags"]:
            release = next((r for r in entry.get("releases") or [] if r["tag"] == rest[2] and not r.get("draft")), None)
            return self._json(200, release_json(full, entry, release), full) if release else self._not_found(full)
        if rest == ["releases"]:
            per_page = int((query.get("per_page") or ["30"])[0])
            page = int((query.get("page") or ["1"])[0])
            listed = sorted((r for r in entry.get("releases") or [] if not r.get("draft")),
                            key=lambda r: r["created"], reverse=True)
            chunk = listed[(page - 1) * per_page: page * per_page]
            return self._json(200, [release_json(full, entry, r) for r in chunk], full)
        if rest and rest[0] == "commits" and len(rest) >= 2:
            ref = "/".join(rest[1:])
            sha = resolve(repo, ref)
            if sha is None:
                return self._json(422, {"message": f"No commit found for SHA: {ref}", "status": "422"}, full)
            if "application/vnd.github.sha" in (self.headers.get("Accept") or ""):
                return self._send(200, sha, "application/vnd.github.sha; charset=utf-8", repo=full)
            return self._json(200, commit_json(full, repo, sha), full)
        if len(rest) == 2 and rest[0] == "compare" and "..." in rest[1]:
            base_ref, head_ref = rest[1].split("...", 1)
            base, head = resolve(repo, base_ref), resolve(repo, head_ref)
            if not base or not head:
                return self._not_found(full)
            ahead = int(git(repo, "rev-list", "--count", f"{base}..{head}").stdout.strip() or 0)
            behind = int(git(repo, "rev-list", "--count", f"{head}..{base}").stdout.strip() or 0)
            status = "identical" if base == head else "ahead" if not behind else "behind" if not ahead else "diverged"
            shas = git(repo, "rev-list", "--reverse", "--max-count=250", f"{base}..{head}").stdout.split()
            return self._json(200, {"status": status, "ahead_by": ahead, "behind_by": behind,
                                    "total_commits": ahead, "commits": [commit_json(full, repo, s) for s in shas],
                                    "files": []}, full)
        if len(rest) == 3 and rest[:2] == ["git", "trees"]:
            listing = git(repo, "ls-tree", rest[2])
            if listing.returncode != 0:
                return self._not_found(full)
            tree = []
            for line in listing.stdout.splitlines():
                meta, name = line.split("\t", 1)
                mode, kind, sha = meta.split()
                tree.append({"path": name, "mode": mode, "type": kind, "sha": sha})
            return self._json(200, {"sha": rest[2], "tree": tree, "truncated": False}, full)
        return self._not_found(full)

    def _web(self, state, parts, query, body):
        if len(parts) < 2:
            return self._proxy(body)
        full, entry = find_repo(state, parts[0], parts[1])
        if entry is None:
            return self._proxy(body)
        rest = parts[2:]
        smart = (parts[1].endswith(".git") or (rest[:1] in (["info"], ["git-upload-pack"], ["git-receive-pack"])))
        push = "git-receive-pack" in self.path
        if entry.get("gone"):
            if smart:
                return self._send(401, "Unauthorized", "text/plain; charset=UTF-8",
                                  {"WWW-Authenticate": 'Basic realm="GitHub"'}, repo=full)
            return self._not_found(full)
        if smart:
            if push:
                self._record(0, full, push=True)
                return self._send(401, "Unauthorized", "text/plain; charset=UTF-8",
                                  {"WWW-Authenticate": 'Basic realm="GitHub"'}, repo=full)
            hosted = os.environ.get("HQ_SIM_HOSTED") == "1"
            slots = self.hosted_git_slot if hosted else self.git_slots
            if not slots.acquire(timeout=180 if hosted else 0):
                return self._send(503, 'simulated Git service busy', 'text/plain', repo=full)
            try:
                return self._git_http(full, entry, rest, query, body)
            finally:
                slots.release()
        if rest == ["releases", "latest"]:
            release = latest_release(entry)
            if not release:
                return self._not_found(full)
            return self._send(302, "", "text/html; charset=utf-8",
                              {"Location": f"https://github.com/{full}/releases/tag/{release['tag']}"}, repo=full)
        if len(rest) == 3 and rest[:2] == ["releases", "tag"]:
            ok = any(r["tag"] == rest[2] and not r.get("draft") for r in entry.get("releases") or [])
            return self._send(200, f"<html><body>{full} {rest[2]}</body></html>", "text/html; charset=utf-8",
                              repo=full) if ok else self._not_found(full)
        if not rest:
            return self._send(200, f"<html><body>{full}</body></html>", "text/html; charset=utf-8", repo=full)
        return self._not_found(full)

    def _raw(self, state, parts, body):
        if len(parts) < 4:
            return self._proxy(body)
        full, entry = find_repo(state, parts[0], parts[1])
        if entry is None:
            return self._proxy(body)
        if entry.get("gone"):
            return self._not_found(full)
        rest = parts[2:]
        for cut in range(1, len(rest)):
            ref, path = "/".join(rest[:cut]), "/".join(rest[cut:])
            sha = resolve(entry["path"], ref)
            if sha:
                shown = git(entry["path"], "show", f"{sha}:{path}", text=False)
                if shown.returncode == 0:
                    return self._send(200, shown.stdout, "text/plain; charset=utf-8", repo=full)
                break
        return self._not_found(full)

    def _git_http(self, full, entry, rest, query, body):
        root = STATE_DIR / "git"
        link = root / f"{full}.git"
        if not link.exists():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(entry["path"])
        hosted = os.environ.get("HQ_SIM_HOSTED") == "1"
        config = {"uploadpack.allowFilter": "true", "uploadpack.allowAnySHA1InWant": "true",
                  "uploadpack.allowReachableSHA1InWant": "true", "uploadpack.allowTipSHA1InWant": "true",
                  "http.receivepack": "false", "safe.directory": "*"}
        if hosted:
            # A CPU quota is not a CPU affinity mask. Bound Git's per-thread
            # delta search and mapping caches on the hosted rehearsal server.
            config.update({"pack.threads": "1", "pack.window": "0",
                           "pack.windowMemory": "16m", "core.deltaBaseCacheLimit": "16m",
                           "core.packedGitWindowSize": "16m", "core.packedGitLimit": "128m"})
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_PROJECT_ROOT": str(root),
               "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": f"/{full}.git/" + "/".join(rest),
               "QUERY_STRING": query, "REQUEST_METHOD": self.command, "REMOTE_ADDR": self.client_address[0],
               "CONTENT_TYPE": self.headers.get("Content-Type") or "", "CONTENT_LENGTH": str(len(body)),
               "GIT_CONFIG_COUNT": str(len(config)), "HOME": str(STATE_DIR)}
        for index, (key, value) in enumerate(config.items()):
            env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
        # A simulated server must have all the objects it serves. Never fetch
        # a missing object back through the very same simulated HTTPS endpoint.
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1")
        if self.headers.get("Git-Protocol"):
            env["HTTP_GIT_PROTOCOL"] = self.headers["Git-Protocol"]
        if self.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        if hosted:
            return self._hosted_git(env, body, full)
        proc = subprocess.Popen(["git", "http-backend"], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def feed():
            try:
                proc.stdin.write(body)
                proc.stdin.close()
            except OSError:
                pass
        threading.Thread(target=feed, daemon=True).start()
        errors: list[bytes] = []
        threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True).start()
        status, headers = 200, []
        while True:
            line = proc.stdout.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            key, _, value = line.decode("latin-1").rstrip("\r\n").partition(":")
            if key.lower() == "status":
                status = int(value.strip().split()[0])
            else:
                headers.append((key, value.strip()))
        self.send_response(status)
        for key, value in headers:
            if key.lower() not in HOP:
                self.send_header(key, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        sent = 0
        while True:
            data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
            if not data:
                break
            sent += len(data)
            self._chunk(data)
        self.wfile.write(b"0\r\n\r\n")
        proc.wait()
        self._record(status, full, bytes=sent, service=rest[-1] if rest else "",
                     stderr=(b"".join(errors).decode("utf-8", "replace")[-300:] or None))

    def _hosted_git(self, env, body, full):
        # Spool in the disposable home. A TLS disconnect must not strand pack
        # workers on full pipes or write a second HTTP response inside a pack.
        with tempfile.TemporaryFile(dir=STATE_DIR) as reply, tempfile.TemporaryFile(dir=STATE_DIR) as errors:
            proc = subprocess.Popen(["git", "http-backend"], env=env, stdin=subprocess.PIPE,
                                    stdout=reply, stderr=errors, start_new_session=True)
            try:
                proc.communicate(body, timeout=180)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL); proc.wait()
                return self._send(504, 'Git pack timed out', 'text/plain', repo=full)
            if proc.returncode:
                return self._send(502, f'Git service exited {proc.returncode}', 'text/plain', repo=full)
            end = reply.tell(); reply.seek(0)
            headers = {}; status = 200
            while True:
                line = reply.readline(8192)
                if line in (b'\r\n', b'\n'): break
                if not line or len(line) >= 8192: raise ValueError('invalid Git CGI header')
                key, value = line.decode('latin-1').split(':', 1)
                if key.lower() == 'status': status = int(value.strip().split()[0])
                elif key.lower() not in HOP: headers[key] = value.strip()
            size = end - reply.tell()
            self.send_response(status)
            for key, value in headers.items(): self.send_header(key, value)
            self.send_header('Content-Length', str(size)); self.end_headers()
            try:
                if self.command != 'HEAD': shutil.copyfileobj(reply, self.wfile, length=65536)
            except OSError:
                self.close_connection = True
                return
            self._record(status, full, bytes=size)

    def _proxy(self, body: bytes):
        """Relay a request for anything this server does not simulate to the real host."""
        upstream = load_state().get("upstream", {}).get(self.host)
        if not upstream:
            return self._send(502, f"fakegh: no address for the real {self.host}", "text/plain")
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        if body:
            headers["Content-Length"] = str(len(body))
        conn = PinnedHTTPS(self.host, upstream, timeout=120, context=ssl.create_default_context())
        try:
            conn.request(self.command, self.path, body=body or None, headers=headers)
            response = conn.getresponse()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in HOP:
                    self.send_header(key, value)
            if self.command == "HEAD" or response.status in (204, 304):
                self.send_header("Content-Length", "0")
                self.end_headers()
                self._record(response.status, None, proxied=True)
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                data = response.read(65536)
                if not data:
                    break
                self._chunk(data)
            self.wfile.write(b"0\r\n\r\n")
            self._record(response.status, None, proxied=True)
        finally:
            conn.close()


# -------------------------------------------------------------------- cli ----

def cmd_init(args) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    repos = {}
    for item in args.repo or []:
        name, path = item.split("=", 1)
        repos[name] = {"path": path, "gone": False, "releases": [], "latest": None}
    upstream = dict(item.split("=", 1) for item in args.upstream or [])
    state_file().write_text(json.dumps({"repos": repos, "upstream": upstream, "counter": 0}, indent=1))
    (STATE_DIR / "requests.jsonl").touch()
    return 0


def apply_promotion(state: dict, full: str, tag: str) -> None:
    entry = state["repos"][full]
    if (entry.get("promote") or {}).get("tag") != tag:
        return
    entry.pop("promote")
    state["counter"] += 1
    old = next((r for r in entry["releases"] if r["tag"] == tag), None)
    entry["releases"] = [r for r in entry["releases"] if r["tag"] != tag]
    entry["releases"].append({"tag": tag, "id": (old or {}).get("id") or 1000 + state["counter"],
                              "created": int(time.time()) + state["counter"], "draft": False, "prerelease": False})
    entry["latest"] = tag


def cmd_release(args) -> int:
    if args.after_script_lookup:
        def pending(state):
            full, entry = find_repo(state, *args.repo.split("/", 1))
            if entry is None or resolve(entry["path"], args.tag) is None:
                raise SystemExit(f"fakegh: {args.repo} has no tag {args.tag}")
            entry["promote"] = {"tag": args.tag}
        update_state(pending)
        return 0

    def change(state):
        full, entry = find_repo(state, *args.repo.split("/", 1))
        if entry is None:
            raise SystemExit(f"fakegh: unknown repository {args.repo}")
        if resolve(entry["path"], args.tag) is None and not args.draft:
            raise SystemExit(f"fakegh: {args.repo} has no tag {args.tag} (only a draft may name a missing tag)")
        state["counter"] += 1
        releases = [r for r in entry["releases"] if r["tag"] != args.tag]
        old = next((r for r in entry["releases"] if r["tag"] == args.tag), None)
        releases.append({"tag": args.tag, "id": (old or {}).get("id") or 1000 + state["counter"],
                         "created": (old or {}).get("created") or int(time.time()) + state["counter"],
                         "draft": args.draft, "prerelease": args.prerelease})
        entry["releases"] = releases
        if not args.draft and not args.prerelease and not args.not_latest:
            entry["latest"] = args.tag   # GitHub's make_latest=true
        elif entry.get("latest") == args.tag:
            entry["latest"] = None
    update_state(change)
    return 0


def cmd_unrelease(args) -> int:
    def change(state):
        _full, entry = find_repo(state, *args.repo.split("/", 1))
        entry["releases"] = [r for r in entry["releases"] if r["tag"] != args.tag]
        if entry.get("latest") == args.tag:
            entry["latest"] = None
    update_state(change)
    return 0


def cmd_gone(args) -> int:
    def change(state):
        _full, entry = find_repo(state, *args.repo.split("/", 1))
        entry["gone"] = args.value == "yes"
    update_state(change)
    return 0


def _requests():
    for line in (STATE_DIR / "requests.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            yield json.loads(line)


def cmd_count(args) -> int:
    lines = list(_requests())
    wanted = args.repo.lower()
    print(sum(1 for entry in lines[args.since:] if (entry.get("repo") or "").lower() == wanted))
    return 0


def cmd_lines(_args) -> int:
    print(sum(1 for _ in _requests()))
    return 0


def cmd_pushes(_args) -> int:
    for entry in _requests():
        if entry.get("push"):
            print(json.dumps(entry))
    return 0


def cmd_serve(args) -> int:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    context.set_alpn_protocols(["http/1.1"])
    server = Server((args.listen, args.port), Handler)
    server.context = context
    print(f"fakegh serving {', '.join(HOSTS)} on {args.listen}:{args.port}", flush=True)
    server.serve_forever()
    return 0


def main() -> int:
    global STATE_DIR
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "serve", "release", "unrelease", "gone", "count", "lines", "pushes"):
        p = sub.add_parser(name)
        p.add_argument("--state", required=True)
        if name == "init":
            p.add_argument("--repo", action="append")
            p.add_argument("--upstream", action="append")
        elif name == "serve":
            p.add_argument("--cert", required=True)
            p.add_argument("--key", required=True)
            p.add_argument("--listen", default="127.0.0.1")
            p.add_argument("--port", type=int, default=443)
        elif name in ("release", "unrelease"):
            p.add_argument("repo")
            p.add_argument("tag")
            if name == "release":
                p.add_argument("--draft", action="store_true")
                p.add_argument("--prerelease", action="store_true")
                p.add_argument("--not-latest", action="store_true")
                p.add_argument("--after-script-lookup", action="store_true",
                               help="publish it as latest right after the next releases/latest "
                                    "lookup made by curl (the device scripts), which still sees the old one")
        elif name == "gone":
            p.add_argument("repo")
            p.add_argument("value", choices=("yes", "no"))
        elif name == "count":
            p.add_argument("repo")
            p.add_argument("--since", type=int, default=0)
    args = parser.parse_args()
    STATE_DIR = Path(args.state)
    return {"init": cmd_init, "serve": cmd_serve, "release": cmd_release, "unrelease": cmd_unrelease,
            "gone": cmd_gone, "count": cmd_count, "lines": cmd_lines, "pushes": cmd_pushes}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
