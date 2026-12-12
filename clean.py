import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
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


REASONS = {
    "K": {"preference", "constraint", "decision", "fact"},
    "R": {"uncertain", "conflict", "incomplete", "independent"},
    "S": {"sensitive"},
    "D": {
        "duplicate",
        "agent-self",
        "process-event",
        "learning-snapshot",
        "superseded",
        "transient",
        "broken",
    },
}
LABEL = {reason: v for v, reasons in REASONS.items() for reason in reasons}
CURRENCY = r"(?:usd[tc]?|eur|rub|gbp|cny|btc|eth|sol|xmr|bnb|ton|bitcoins?|ether|ethereum|биткоин\w*|руб(?:л\w*)?|доллар\w*|евро|dollars?|euros?)"
HIDE = {
    "credentials": re.compile(
        r"(?i)\b(?:access details|login details|credentials?|passwords?|pass\s*phrase|api[ _-]?key|private key|secret|данные доступа|парол\w*|токен\w*|ключ\w* доступа)\b|(?:login|token|secret|key|логин)\s*[:=]|(?<![./\w-])[\w.-]+/[^/\s]+(?!\w)"
    ),
    "financial": re.compile(
        r"(?i)\b(?:owes?|owed|debts?|loans?|borrowed|lent|mortgage|долг(?!осроч)\w*|займ\w*|кредит\w*|задолж\w*|"
        r"bank (?:account|balance)|account balance|crypto (?:holdings|assets|wallet)|крипто(?:кошел|актив)\w*|"
        r"на сч[её]т[еу]|остаток на карте|банковск\w* сч[её]т\w*)\b|"
        r"\b(?:balance|salary|savings|holdings|wallet|баланс[аеуы]?|остаток|зарплат\w*|кошел[её]\w*)\b\D{0,32}\d|"
        rf"[$€₽£¥]\s*\d|\d\s*(?:[$€₽£¥]|{CURRENCY}\b)|\b{CURRENCY}\b\s*[:=]?\s*[-+]?\d"
    ),
}
MASK = {
    "token": re.compile(
        r"(?i)\bbearer\s+\S+|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ)[\w.=-]+|\b[A-Za-z0-9_-]{32,}\b"
    ),
    "contact": re.compile(r"[\w.+-]+@[\w.-]+|(?<!\w)@[\w-]+"),
    "address": re.compile(
        r"(?i)(?:\b(?:[a-f\d]{1,4}:){7}[a-f\d]{1,4}\b|\b(?:\d{1,3}\.){3}\d{1,3}|\blocalhost\b|\b[\w.-]+(?=:\d{2,5}\b)|\[?[a-f\d:]*::[a-f\d:]*\]?)(?::\d+)?"
    ),
    "phone": re.compile(r"(?<!\w)\+?\d(?:[ ().-]*\d){8,}(?!\w)"),
}


URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")


def mask(text):
    text, urls = URL.subn("[address]", text)
    for kind, pattern in HIDE.items():
        if pattern.search(text):
            return "[hidden]", [kind]
    flags = ["address"] if urls else []
    for kind, pattern in MASK.items():
        text, count = pattern.subn("[" + kind + "]", text)
        if count:
            flags.append(kind)
    return text, flags


def preview(data, n, verdict):
    row = json.loads(data)
    content, flags = mask(row["content"])
    if verdict == "S" or flags:
        content = "[hidden]"
    item = {"ref": n + 1, "id": row["id"], "content": content, "flags": flags}
    if verdict == "S":
        item["previous"] = "S"
    if "duplicate_of" in row:
        item["duplicate_of"] = row["duplicate_of"]
    return item


def related(db, ref):
    source = db.execute(
        "select data,verdict from records where n=?", (ref - 1,)
    ).fetchone()
    require(source, "Unknown reference")
    anchor = preview(source[0], ref - 1, source[1])
    require(not anchor["flags"] and source[1] != "S", "Sensitive reference")
    origin = json.loads(source[0])
    words = set(re.findall(r"\w+", anchor["content"].casefold()))
    matches = []
    for n, data, v in db.execute(
        "select n,data,verdict from records where n!=? and coalesce(verdict,'')!='S' order by n",
        (ref - 1,),
    ):
        row = json.loads(data)
        if row["content"] == origin["content"]:
            same = all(
                row[k] == origin[k] for k in ("observer_id", "session_id", "level")
            )
            kind, score = ("exact" if same else "independent"), 1.0
        else:
            other = set(re.findall(r"\w+", row["content"].casefold()))
            common = len(words & other)
            if common < 3:
                continue
            score = common / len(words | other)
            if score < 0.65:
                continue
            kind = "similar"
        item = preview(data, n, v)
        if not item["flags"]:
            matches.append(
                {
                    "ref": n + 1,
                    "match": kind,
                    "score": round(score, 3),
                    "verdict": v,
                    "content": item["content"],
                }
            )
    matches.sort(key=lambda m: (m["match"] != "exact", -m["score"]))
    return {
        "anchor": anchor,
        "matches": matches[:10],
        "omitted": max(0, len(matches) - 10),
    }


def decisions(args, items):
    if args.command == "save":
        labels = "".join(args.labels.split())
        reasons = args.reasons.split()
        require(
            len(labels) == len(reasons) == len(items),
            "Expected one label and reason per record",
        )
        return list(zip(labels, reasons))
    by_ref = {str(item["ref"]): "sensitive" for item in items if item["flags"]}
    for entry in args.entries:
        ref, _, reason = entry.partition(":")
        require(
            ref not in by_ref and reason in LABEL,
            "Repeated or protected reference, or invalid reason",
        )
        by_ref[ref] = reason
    require(
        by_ref.keys() == {str(i["ref"]) for i in items},
        "Missing or unexpected reference",
    )
    return [(LABEL[r], r) for r in (by_ref[str(i["ref"])] for i in items)]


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
    with closing(sqlite3.connect(path)) as db, db:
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
                    "insert into records (n,id,data) values (?,?,?)",
                    (n, row["id"], json.dumps(item)),
                )
        require(state, "Run snapshot first")
        token, pages = state
        if args.command == "cleanup":
            require(args.token == token, "Snapshot mismatch")
            db.execute("delete from records")
            db.execute("delete from state")
            return {"cleared": token}
        if "reason" not in {r[1] for r in db.execute("pragma table_info(records)")}:
            db.execute("alter table records add column reason text")
            db.execute("alter table records add column queue text")
        if args.command == "related":
            return dict(snapshot=token, **related(db, args.ref))
        if args.command in ("recheck", "reopen"):
            require(
                not db.execute(
                    "select 1 from records where verdict is null or queue is not null limit 1"
                ).fetchone(),
                "Finish the current review first",
            )
            if args.command == "reopen":
                require(args.token == token, "Snapshot mismatch")
                changed = db.execute(
                    "update records set queue=? where n=?",
                    (uuid.uuid4().hex, args.ref - 1),
                )
            else:
                require(
                    args.limit is None or args.limit > 0, "Expected a positive limit"
                )
                changed = db.execute(
                    "update records set queue=? where n in ("
                    "select n from records where verdict=? order by random() limit ?)",
                    (uuid.uuid4().hex, args.label, args.limit or -1),
                )
            require(changed.rowcount, "No matching records")
        pending = db.execute(
            "select count(*) from records where queue is not null"
        ).fetchone()[0]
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
        status.update(
            pending=pending,
            sensitive=counts.get("S", 0),
            reasons=dict(
                db.execute(
                    "select coalesce(reason,'legacy'),count(*) from records where verdict is not null group by 1"
                )
            ),
        )
        if args.command in ("snapshot", "progress", "recheck", "reopen"):
            return status
        if args.command in ("plan", "apply"):
            require(reviewed == total and not pending, "Finish the review first")
            candidates = {}
            for key in args.ids:
                result = db.execute(
                    "select data,reason from records where id=? and verdict='D'", (key,)
                ).fetchone()
                require(
                    result and result[1] in REASONS["D"],
                    "Recheck candidates before planning",
                )
                require(
                    not mask(json.loads(result[0])["content"])[1],
                    "Sensitive selection blocked",
                )
                candidate = json.loads(result[0])
                if result[1] == "duplicate":
                    require(
                        db.execute(
                            "select 1 from records where id=? and verdict='K'",
                            (candidate.get("duplicate_of"),),
                        ).fetchone(),
                        "Missing retained duplicate source",
                    )
                else:
                    candidate.pop("duplicate_of", None)
                candidates[key] = candidate
            return candidates
        offset = getattr(args, "offset", 0)
        require(offset >= 0, "Invalid offset")
        if args.command == "report":
            status["items"] = [
                dict(preview(data, n, v), verdict=v, reason=reason or "legacy")
                for n, data, v, reason in db.execute(
                    "select n,data,verdict,reason from records where verdict in ('D','R','S') order by n limit 25 offset ?",
                    (offset,),
                )
            ]
            return status
        if args.command == "audit":
            status["items"] = [
                preview(*r)
                for r in db.execute(
                    "select data,n,verdict from records where n>=? order by n limit 25",
                    (offset,),
                )
            ]
            return status
        rows = list(
            db.execute(
                "select n,data,queue,verdict from records where verdict is null or queue is not null order by n limit 25"
            )
        )
        items = [preview(data, n, v) for n, data, _, v in rows]
        batch = digest([token, [(n, q) for n, _, q, _ in rows], items])
        if args.command in ("save", "decide"):
            require(rows and args.batch == batch, "Empty or stale batch")
            choices = decisions(args, items)
            for item, (v, reason) in zip(items, choices, strict=True):
                n = item["ref"] - 1
                require(
                    v in REASONS and reason in REASONS[v],
                    "Invalid reason or label",
                )
                require(not item["flags"] or v == "S", "Flagged items require S")
                require(
                    item.get("previous") != "S" or v in ("R", "S"),
                    "Hidden items cannot become K or D",
                )
                if reason == "duplicate":
                    require(
                        "duplicate_of" in item
                        and db.execute(
                            "select 1 from records where id=? and verdict='K'",
                            (item["duplicate_of"],),
                        ).fetchone(),
                        "Missing retained duplicate source",
                    )
                db.execute(
                    "update records set verdict=?,reason=?,queue=null where n=?",
                    (v, reason, n),
                )
            return {
                "reviewed": reviewed if pending else reviewed + len(rows),
                "pending": max(0, pending - len(rows)),
            }
        if args.command == "resume" and args.compact:
            for item in items:
                if not item["flags"] and "duplicate_of" in item:
                    item["duplicate_ref"], item["source_verdict"] = db.execute(
                        "select n+1,verdict from records where id=?",
                        (item["duplicate_of"],),
                    ).fetchone()
            return {
                "snapshot": token,
                "batch": batch,
                "remaining": pending or total - reviewed,
                "auto_sensitive": [i["ref"] for i in items if i["flags"]],
                "items": [
                    {
                        k: v
                        for k, v in i.items()
                        if k not in ("flags", "id", "duplicate_of")
                    }
                    for i in items
                    if not i["flags"]
                ],
            }
        status.update(offset=rows[0][0] if rows else total, batch=batch, items=items)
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
    sub.add_parser("resume").add_argument("--compact", action="store_true")
    sub.add_parser("related").add_argument("ref", type=int)
    reopen = sub.add_parser("reopen")
    reopen.add_argument("token")
    reopen.add_argument("ref", type=int)
    decide = sub.add_parser("decide")
    decide.add_argument("batch")
    decide.add_argument("entries", nargs="*")
    for cmd in ("snapshot", "progress"):
        sub.add_parser(cmd)
    sub.add_parser("report").add_argument("offset", type=int, nargs="?", default=0)
    save = sub.add_parser("save")
    save.add_argument("batch")
    save.add_argument("labels")
    save.add_argument("reasons")
    recheck = sub.add_parser("recheck")
    recheck.add_argument("label", choices=list(REASONS))
    recheck.add_argument("--limit", type=int)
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

        if source := candidates[key].get("duplicate_of"):
            require(
                source in rows
                and all(
                    rows[source].get(k) == rows[key].get(k)
                    for k in ("content", "observer_id", "session_id", "level")
                ),
                "Duplicate source missing or changed",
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
