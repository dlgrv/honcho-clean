import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOME = Path.home() / ".honcho"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


class Honcho:
    def __init__(self):
        config = json.loads((HOME / "config.json").read_text())
        base = config["baseUrl"].rstrip("/")
        url = urlsplit(base)
        require(
            url.scheme == "https"
            or (
                url.scheme == "http"
                and url.hostname in ("localhost", "127.0.0.1", "::1")
            ),
            "Use HTTPS or a loopback address",
        )
        require(
            url.hostname and not (url.username or url.query or url.fragment),
            "Invalid base URL",
        )
        self.peer = config["peerName"]
        workspace = config["hosts"]["dsh"]["workspace"]
        require(
            self.peer and re.fullmatch(r"[\w-]+", workspace),
            "Check peerName and workspace",
        )
        self.root = (
            base if base.endswith("/v3") else base + "/v3"
        ) + f"/workspaces/{workspace}/conclusions"
        self.headers = {"Content-Type": "application/json"}
        key = config.get("apiKey")
        if key == "${HONCHO_API_KEY}":
            key = os.environ.get("HONCHO_API_KEY")
            if not key and sys.platform == "darwin":
                key = subprocess.run(
                    ["/bin/launchctl", "getenv", "HONCHO_API_KEY"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
            require(key, "Set HONCHO_API_KEY before running the helper")
        if key:
            self.headers["Authorization"] = "Bearer " + key
        self.http = build_opener(NoRedirect)

    def request(self, path, method, body=None):
        req = Request(self.root + path, data=body, headers=self.headers, method=method)
        with self.http.open(req, timeout=25) as response:
            require(200 <= response.status < 300, "API request failed")
            if method == "POST":
                return json.load(response)

    def rows(self, *, first_page_only=False):
        body = json.dumps({"filters": {"observed_id": self.peer}}).encode()
        result = {}
        cursor = ""
        seen = set()
        while True:
            require(cursor not in seen, "Repeated cursor")
            seen.add(cursor)
            data = self.request(
                f"/list?cursor={quote(cursor, safe='')}&size=50", "POST", body
            )
            self.pages = len(seen)
            for row in data["items"]:
                key = row["id"]
                require(
                    row["observed_id"] == self.peer,
                    "Unexpected observed peer; stopping",
                )
                require(
                    re.fullmatch(r"[a-zA-Z0-9_-]+", key) and key not in result,
                    "Duplicate or invalid ID",
                )
                result[key] = row
            if first_page_only:
                return result
            require("next_page" in data, "This server must support cursor pagination")
            cursor = data["next_page"]
            if not cursor:
                return result
            require(data["items"], "Unexpected empty page")


def review(api, args):
    folder = HOME / "honcho-clean"
    folder.mkdir(mode=0o700, exist_ok=True)
    require(
        not folder.is_symlink() and not folder.stat().st_mode & 0o077,
        "Private audit folder required",
    )
    path = folder / ("audit-" + digest([api.root, api.peer]) + ".sqlite")
    require(not path.is_symlink(), "Invalid audit path")
    if args.command != "snapshot":
        require(path.is_file(), "Run snapshot first")
    os.umask(0o077)
    with sqlite3.connect(path) as db:
        db.execute("pragma secure_delete=on")
        db.execute("begin immediate")
        db.execute("create table if not exists state (token text, pages integer)")
        db.execute(
            "create table if not exists records (n integer primary key, id text unique, data text, verdict text)"
        )
        state = db.execute("select token,pages from state").fetchone()
        if args.command == "snapshot" and not state:
            rows = api.rows()
            state = (uuid.uuid4().hex, api.pages)
            db.execute("insert into state values (?,?)", state)
            seen = {}
            for n, row in enumerate(
                sorted(rows.values(), key=lambda r: (r["created_at"], r["id"]))
            ):
                scope = tuple(
                    row.get(k)
                    for k in ("content", "observer_id", "session_id", "level")
                )
                item = {
                    k: row.get(k)
                    for k in (
                        "id",
                        "content",
                        "observer_id",
                        "session_id",
                        "level",
                        "created_at",
                    )
                }
                if scope in seen:
                    item["duplicate_of"] = seen[scope]
                else:
                    seen[scope] = row["id"]
                db.execute(
                    "insert into records values (?,?,?,NULL)",
                    (n, row["id"], json.dumps(item)),
                )
        require(state, "Run snapshot first")
        token, pages = state
        if args.command == "cleanup":
            require(args.token == token, "Snapshot mismatch")
            db.execute("delete from records")
            db.execute("delete from state")
            return {"cleared": token}
        counts = dict(
            db.execute("select verdict,count(*) from records group by verdict")
        )
        total = sum(counts.values())
        reviewed = total - counts.get(None, 0)
        status = {
            "snapshot": token,
            "pages": pages,
            "total": total,
            "reviewed": reviewed,
            "keep": counts.get("K", 0),
            "review": counts.get("R", 0),
            "candidates": counts.get("D", 0),
        }
        if args.command in ("snapshot", "progress"):
            return status
        if args.command in ("plan", "apply"):
            require(reviewed == total, "Finish the audit first")
            for key in args.ids:
                record = db.execute(
                    "select data from records where id=? and verdict='D'", (key,)
                ).fetchone()
                require(record, "Not a reviewed candidate")
            return {
                k: json.loads(v)
                for k, v in db.execute("select id,data from records where verdict='D'")
            }
        offset = getattr(args, "offset", None)
        if offset is None:
            offset = reviewed
        require(offset >= 0, "Invalid offset")
        if args.command == "report":
            status["items"] = [
                dict(json.loads(data), verdict=v)
                for data, v in db.execute(
                    "select data,verdict from records where verdict in ('D','R') order by n limit 25 offset ?",
                    (offset,),
                )
            ]
            return status
        batch = digest([token, offset])
        if args.command == "save":
            require(
                args.batch == batch
                and re.fullmatch("[KDR]+", args.labels)
                and len(args.labels) == min(25, total - reviewed),
                "Invalid labels or stale batch",
            )
            db.executemany(
                "update records set verdict=? where n=?",
                [(v, reviewed + i) for i, v in enumerate(args.labels)],
            )
            return {"reviewed": reviewed + len(args.labels)}
        status.update(
            offset=offset,
            batch=batch,
            items=[
                json.loads(r[0])
                for r in db.execute(
                    "select data from records where n>=? order by n limit 25", (offset,)
                )
            ],
        )
        return status


def execute():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("audit").add_argument("offset", type=int, nargs="?", default=0)
    sub.add_parser("plan").add_argument("ids", nargs="+")
    apply = sub.add_parser("apply")
    apply.add_argument("code")
    apply.add_argument("ids", nargs="+")
    sub.add_parser("sample")
    for cmd in ("snapshot", "progress", "resume"):
        sub.add_parser(cmd)
    sub.add_parser("report").add_argument("offset", type=int, nargs="?", default=0)
    save = sub.add_parser("save")
    save.add_argument("batch")
    save.add_argument("labels")
    sub.add_parser("cleanup").add_argument("token")
    args = parser.parse_args()
    api = Honcho()
    if args.command == "sample":
        sample = api.rows(first_page_only=True).values()
        distinct = {row["content"] for row in sample}
        return {"sampled": len(sample), "exact_repeats": len(sample) - len(distinct)}
    candidates = review(api, args)
    if args.command not in ("plan", "apply"):
        return candidates
    rows = api.rows()
    for key in args.ids:
        require(
            key in rows
            and all(
                rows[key].get(k) == v
                for k, v in candidates[key].items()
                if k != "duplicate_of"
            ),
            "Candidate changed since review",
        )

    ids = sorted(set(args.ids))
    require(
        len(ids) == len(args.ids) and set(ids) <= rows.keys(),
        "Unknown or duplicate IDs",
    )
    selected = [rows[i] for i in ids]
    code = digest([api.root, api.peer, selected])
    if args.command == "plan":
        return {
            "code": code,
            "items": [{"id": r["id"], "content": r["content"]} for r in selected],
        }
    require(args.code == code, "Invalid code or changed selection")
    folder = HOME / "honcho-clean"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"backup-{uuid.uuid4().hex}.json"
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as file:
        json.dump(
            {"endpoint": api.root, "peer": api.peer, "items": selected},
            file,
            ensure_ascii=False,
        )
        file.flush()
        os.fsync(file.fileno())
    print("Export:", path, file=sys.stderr)
    done = []
    for key in ids:
        try:
            api.request("/" + key, "DELETE")
        except (OSError, ValueError) as error:
            print(
                "Stopped at", key, type(error).__name__, "2xx:", done, file=sys.stderr
            )
            break
        done.append(key)
    after = api.rows()
    report = {
        "before": len(rows),
        "after": len(after),
        "acknowledged": done,
        "remaining": sorted(set(ids) & after.keys()),
    }
    if done != ids or set(after) != set(rows) - set(ids):
        raise ValueError("Verification failed: " + json.dumps(report))
    return report


if __name__ == "__main__":
    try:
        print(json.dumps(execute(), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(
            str(error)
            if type(error) is ValueError
            else f"Error {type(error).__name__}: {getattr(error, 'code', 'check your configuration and API')}"
        )
