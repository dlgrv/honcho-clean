import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit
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
        page = 1
        while True:
            data = self.request(f"/list?page={page}&size=50", "POST", body)
            if page == 1:
                total = data["total"]
            require(total == data["total"], "Record count changed during pagination")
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
            if page >= data["pages"]:
                break
            require(data["items"], "Unexpected empty page")
            page += 1
        require(len(result) == total, "Incomplete result set")
        return result


def execute():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("audit").add_argument("offset", type=int, nargs="?", default=0)
    sub.add_parser("plan").add_argument("ids", nargs="+")
    apply = sub.add_parser("apply")
    apply.add_argument("code")
    apply.add_argument("ids", nargs="+")
    sub.add_parser("sample")
    args = parser.parse_args()
    api = Honcho()
    if args.command == "sample":
        sample = api.rows(first_page_only=True).values()
        distinct = {row["content"] for row in sample}
        return {"sampled": len(sample), "exact_repeats": len(sample) - len(distinct)}
    rows = api.rows()
    if args.command == "audit":
        require(args.offset >= 0, "Offset must be nonnegative")
        ordered = sorted(rows.values(), key=lambda r: (r["created_at"], r["id"]))
        fields = ("id", "observer_id", "session_id", "level", "created_at", "content")
        items = [
            {k: r.get(k) for k in fields}
            for r in ordered[args.offset : args.offset + 25]
        ]
        return {"total": len(rows), "snapshot": digest(rows), "items": items}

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
