"""노션의 수정 기록을 커밋 로그처럼 보여줘요.

노션 데스크톱 앱이 저장해 둔 캐시(notion.db)를 읽기 전용으로 열어요.
API, 브라우저, 네트워크는 쓰지 않아요. 노션 내용은 절대 고치지 않아요.

  python notion_changes.py --setup "페이지 제목이나 링크"   처음 한 번, 지켜볼 페이지 정하기
  python notion_changes.py                지난번 확인 뒤로 바뀐 것
  python notion_changes.py --since 3h     최근 3시간 (30m, 2d, 2026-12-22 도 가능)
  python notion_changes.py --page ADR     제목에 ADR이 들어간 페이지만
  python notion_changes.py --watch        켜 두면 바뀔 때마다 한 줄씩 나와요
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time

if sys.platform == "darwin":  # 맥에서는 아직 시험하지 못했어요
    APP_DATA = pathlib.Path.home() / "Library" / "Application Support"
else:
    APP_DATA = pathlib.Path(os.environ.get("APPDATA", pathlib.Path.home()))
NOTION_DB = APP_DATA / "Notion" / "notion.db"
HOME = pathlib.Path(os.environ.get("NOTION_CHANGES_HOME", pathlib.Path.home() / ".notion-changes"))
CONFIG = HOME / "config.json"  # {"root": 페이지 id, "out": md를 저장할 폴더}
STATE_DB = HOME / "state.db"
BUCKET_MS = 10 * 60 * 1000  # 같은 사람이 10분 안에 고친 건 한 묶음
DAY_MS = 24 * 60 * 60 * 1000
NEEDED = {"id", "type", "properties", "content", "format", "parent_id", "alive",
          "last_edited_time", "last_edited_by_id", "collection_id"}


def loads(raw, default):
    try:
        value = json.loads(raw) if raw else default
    except ValueError:
        return default
    return default if value is None else value


def read_config():
    return loads(CONFIG.read_text(encoding="utf-8"), {}) if CONFIG.exists() else {}


def find_page_id(text):
    """노션 링크나 페이지 id에서 id만 꺼내요."""
    match = re.search(r"[0-9a-f]{32}", text.split("?")[0].replace("-", "").lower())
    if not match:
        return None
    h = match[0]
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def configured_root():
    root = read_config().get("root")
    if not root:
        sys.exit('지켜볼 페이지를 먼저 정해 주세요: python notion_changes.py --setup "페이지 제목이나 링크"')
    return root


def setup(text):
    """지켜볼 맨 위 페이지를 정해요. 그 아래 페이지까지 모두 보여줘요."""
    con = sqlite3.connect(NOTION_DB.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        pages = {i: rich_text(loads(p, {}).get("title"), {}, {}) for i, p in
                 con.execute("select id,properties from block where type='page' and alive=1")}
    finally:
        con.close()
    pid = find_page_id(text)
    found = [pid] if pid in pages else [i for i, t in pages.items() if text.lower() in t.lower()]
    exact = [i for i in found if pages[i].lower() == text.lower()]
    found = exact if len(exact) == 1 else found
    if len(found) != 1:
        print("맞는 페이지가 없어요. 노션 앱에서 그 페이지를 한 번 열어 주세요." if not found
              else "맞는 페이지가 여러 개예요. 링크로 다시 정해 주세요:")
        for i in found[:15]:
            print(f"  {pages[i] or '(제목 없음)'}  {i.replace('-', '')}")
        sys.exit(1)
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps({**read_config(), "root": found[0]}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"이제 '{pages[found[0]]}' 아래를 지켜봐요. 설정: {CONFIG}")


def rich_text(parts, names, titles):
    """노션의 글자 조각 목록을 보통 글자로 바꿔요. ‣ 는 사람·페이지·날짜 멘션이에요."""
    out = []
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, list) or not part:
            continue
        text = str(part[0])
        if text == "‣":
            for mark in part[1] if len(part) > 1 else []:
                if mark[0] == "u":
                    text = "@" + (names.get(mark[1]) or "?")
                elif mark[0] == "p":
                    text = "[" + (titles.get(mark[1]) or "페이지") + "]"
                elif mark[0] == "d":
                    text = mark[1].get("start_date", "")
        out.append(text)
    return "".join(out)


class Snapshot:
    """지금 캐시에 있는, 정해 둔 페이지 아래의 모든 내용."""

    def __init__(self, path, root):
        con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            con.execute("begin")
            columns = {r[1] for r in con.execute("pragma table_info(block)")}
            if NEEDED - columns:
                sys.exit("노션 앱의 저장 구조가 바뀌었어요. 없는 칸: " + ", ".join(sorted(NEEDED - columns)))
            blocks = con.execute(
                "select id,type,properties,content,format,parent_id,alive,"
                "last_edited_time,last_edited_by_id from block").fetchall()
            self.names = dict(con.execute("select id,name from notion_user"))
            collections = con.execute("select id,parent_id,schema from collection").fetchall()
            me = con.execute("select id from user_root limit 1").fetchone()
        finally:
            con.close()

        self.me = me[0] if me else None
        parent = {b[0]: b[5] for b in blocks}
        parent.update({cid: pid for cid, pid, _ in collections})
        schema = {cid: loads(s, {}) for cid, _, s in collections}
        props = {b[0]: loads(b[2], {}) for b in blocks}
        fmt = {b[0]: loads(b[4], {}) for b in blocks if b[1] == "table"}
        kind = {b[0]: b[1] for b in blocks}
        self.titles = {}
        for b in blocks:
            if b[1] == "page":
                self.titles[b[0]] = rich_text(props[b[0]].get("title"), self.names, {})

        self.blocks = {}
        for bid, btype, _, content, _, pid, alive, edited, editor in blocks:
            page = self._page_under(root, bid, parent, kind)
            if page is None:
                continue
            self.blocks[bid] = {
                "type": btype, "page": page, "parent": pid, "alive": 1 if alive else 0,
                "content": loads(content, []), "edited": int(edited or 0), "editor": editor,
                "text": self._text(btype, props[bid], fmt.get(pid, {}), schema.get(pid, {})),
            }

    @staticmethod
    def _page_under(root, bid, parent, kind):
        page, node = None, bid
        for _ in range(80):
            if node is None:
                return None
            if page is None and kind.get(node) == "page":
                page = node
            if node == root:
                return page
            node = parent.get(node)
        return None

    def _text(self, btype, props, table_format, schema):
        def read(key):
            return rich_text(props.get(key), self.names, self.titles)

        if btype == "table_row":
            order = table_format.get("table_block_column_order") or list(props)
            cells = [read(k) for k in order]
            return " | ".join(cells) if any(cells) else ""
        if btype in ("image", "file", "video", "pdf"):
            return " ".join(x for x in (f"[{btype}]", read("caption") or read("title")) if x)
        text = read("title")
        if btype == "to_do":
            return ("[x] " if read("checked") == "Yes" else "[ ] ") + text
        if btype == "page":  # 업무 카드의 상태·담당자 같은 속성
            extra = [f"{schema[k].get('name', k)}={read(k)}" for k in sorted(props) if k != "title" and k in schema]
            return " · ".join([text] + extra)
        return text

    def missing(self, page):
        """앱이 아직 받아 두지 않은 줄의 수."""
        count, todo = 0, [page]
        while todo:
            for child in self.blocks[todo.pop()]["content"]:
                block = self.blocks.get(child)
                if block is None:
                    count += 1
                elif block["type"] != "page":
                    todo.append(child)
        return count


def open_state(path, root):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.executescript("""
        create table if not exists block(id text primary key, type text, page text, parent text,
            alive int, content text, edited int, editor text, text text);
        create table if not exists change(n integer primary key, found int, edited int, editor text,
            page text, page_title text, kind text, before text, after text, shown int default 0);
        create table if not exists meta(key text primary key, value text);
    """)
    with con:
        saved = con.execute("select value from meta where key='root'").fetchone()
        if saved and saved[0] != root:  # 지켜볼 페이지를 바꾸면 처음부터 다시 비교해요
            con.executescript("delete from block; delete from change; delete from meta;")
        con.execute("insert or replace into meta values('root',?)", (root,))
    return con


def compare(old, snap):
    """이전 저장본과 비교해요. kind: add, edit, del, fill(늦게 받은 내용), touch(글자 변화 없음)."""
    status, changes = {}, []

    def newcomer(bid):
        # 부모의 예전 목록에 이미 있던 줄이면, 새로 쓴 게 아니라 앱이 늦게 받은 거예요.
        chain, node = [], bid
        while node not in status:
            block = snap.blocks.get(node)
            if block is None or node in old:
                status[node] = "fill"
                break
            before = old.get(block["parent"])
            if before is not None:
                status[node] = "fill" if node in before["content"] else "add"
                break
            chain.append(node)
            node = block["parent"]
        for item in chain:
            status[item] = status[node]
        return status[bid]

    def record(kind, block, before="", after=""):
        changes.append((block["edited"], block["editor"], block["page"], kind, before, after))

    detailed = set()
    for bid, now in snap.blocks.items():
        was = old.get(bid)
        if was is None:
            if now["alive"] and now["text"].strip():
                record(newcomer(bid), now, after=now["text"])
                detailed.add(now["page"])
        elif was["alive"] and not now["alive"]:
            record("del", now, before=was["text"] or "(빈 줄)")
            detailed.add(now["page"])
        elif not was["alive"] and now["alive"]:
            record("add", now, after=now["text"] or "(빈 줄)")
            detailed.add(now["page"])
        elif was["text"] != now["text"]:
            record("edit", now, was["text"], now["text"])
            detailed.add(now["page"])
    for bid, was in old.items():
        if bid in snap.blocks or not was["alive"]:
            continue
        parent = snap.blocks.get(was["parent"])
        # 부모 목록에서도 빠졌을 때만 삭제예요. 아니면 앱이 캐시를 비운 거예요.
        if parent and bid not in parent["content"]:
            changes.append((parent["edited"], parent["editor"], was["page"], "del", was["text"] or "(빈 줄)", ""))
            detailed.add(was["page"])
    for bid, now in snap.blocks.items():
        was = old.get(bid)
        if now["type"] == "page" and was and now["alive"] and now["edited"] > was["edited"] and bid not in detailed:
            record("touch", now, after=str(snap.missing(bid)))
    return changes


def update(state, snap, now_ms):
    """저장본을 최신으로 바꾸고 새로 찾은 변화를 기록해요. 첫 실행이면 True."""
    with state:
        state.execute("begin immediate")
        old = {r[0]: {"type": r[1], "page": r[2], "parent": r[3], "alive": r[4], "content": set(loads(r[5], [])),
                      "edited": r[6], "editor": r[7], "text": r[8]} for r in state.execute("select * from block")}
        first = not old
        if first:
            state.execute("insert or replace into meta values('baseline',?)", (str(now_ms),))
        else:
            baseline = get_baseline(state)
            for edited, editor, page, kind, before, after in compare(old, snap):
                if kind == "fill" and edited < baseline - DAY_MS:
                    continue  # 예전에 쓴 글을 이제 받은 것뿐이에요
                state.execute(
                    "insert into change(found,edited,editor,page,page_title,kind,before,after) values(?,?,?,?,?,?,?,?)",
                    (now_ms, edited, editor, page, snap.titles.get(page, ""), kind, before, after))
        state.execute("delete from block")
        state.executemany("insert into block values(?,?,?,?,?,?,?,?,?)", [
            (i, b["type"], b["page"], b["parent"], b["alive"], json.dumps(b["content"]), b["edited"], b["editor"], b["text"])
            for i, b in snap.blocks.items()])
    return first


def get_baseline(state):
    row = state.execute("select value from meta where key='baseline'").fetchone()
    return int(row[0]) if row else 0


def parse_since(text, now_ms):
    match = re.fullmatch(r"(\d+)([mhd])", text)
    if match:
        return now_ms - int(match[1]) * {"m": 60_000, "h": 3_600_000, "d": DAY_MS}[match[2]]
    try:
        return int(dt.datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        sys.exit(f"--since 값을 읽을 수 없어요: {text} (예: 30m, 3h, 2d, 2026-12-22)")


def last_edits(snap, start, end):
    """저장본이 생기기 전 기간은 줄마다 남은 마지막 수정 시각으로 보여줘요."""
    rows = []
    for b in snap.blocks.values():
        if start <= b["edited"] < end and (b["type"] == "page" or b["text"].strip()):
            kind = "last" if b["alive"] else "del"
            if b["type"] == "page" and b["alive"]:
                rows.append((b["edited"], b["editor"], b["page"], snap.titles.get(b["page"], ""), "page", "", ""))
            else:
                rows.append((b["edited"], b["editor"], b["page"], snap.titles.get(b["page"], ""), kind, b["text"], b["text"]))
    return rows


def short(text, limit):
    text = " ".join(text.split())
    return text if not limit or len(text) <= limit else text[:limit - 1] + "…"


def diff(before, after, limit):
    """앞뒤로 같은 부분은 줄여서, 바뀐 곳이 보이게 해요."""
    a, b = " ".join(before.split()), " ".join(after.split())
    if limit and max(len(a), len(b)) > limit:
        head = 0
        while head < min(len(a), len(b)) and a[head] == b[head]:
            head += 1
        head = max(0, head - 12)
        if head:
            a, b = "…" + a[head:], "…" + b[head:]
    return f"{short(a, limit)}  →  {short(b, limit)}"


def render(rows, snap, args):
    """(edited, editor, page, title, kind, before, after) 목록을 최신순으로 출력해요."""
    if args.page:
        rows = [r for r in rows if args.page.lower() in (r[3] or "").lower()]
    mine = [r for r in rows if r[1] == snap.me]
    if not args.me:
        rows = [r for r in rows if r[1] != snap.me]
    groups = {}
    for r in rows:
        groups.setdefault((r[0] // BUCKET_MS, r[2], r[1]), []).append(r)
    limit = 0 if args.full else 90
    for key in sorted(groups, key=lambda k: max(r[0] for r in groups[k]), reverse=not args.watch):
        items = groups[key]
        when = dt.datetime.fromtimestamp(max(r[0] for r in items) / 1000)
        stamp = when.strftime("%H:%M" if when.date() == dt.date.today() else "%m-%d %H:%M")
        title = items[0][3] or "(제목 없음)"
        print(f"\n{stamp}  {snap.names.get(key[2]) or '알 수 없음'}  {title}")
        details = [r for r in items if r[4] not in ("page", "touch")]
        for r in details if args.full else details[:args.lines]:
            sign = {"add": "+", "del": "-", "edit": "~", "fill": "·", "last": "·"}[r[4]]
            body = diff(r[5], r[6], limit) if r[4] == "edit" else short(r[6] or r[5], limit)
            print(f"  {sign} {body}")
        if not args.full and len(details) > args.lines:
            print(f"    … {len(details) - args.lines}줄 더")
        if not details:
            page = snap.blocks.get(key[1])
            missing = snap.missing(key[1]) if page else 0
            if missing:
                print(f"  ? 앱이 아직 못 받은 내용이 {missing}줄 있어요. 노션 앱에서 이 페이지를 한 번 열면 채워져요")
            elif items[0][4] == "page":
                print("  ? 무엇을 고쳤는지는 남아 있지 않아요")
            else:
                print("  ? 글자는 그대로예요 (서식, 순서, 아이콘 등)")
    if mine and not args.me:
        pages = {r[3] or "(제목 없음)" for r in mine}
        print(f"\n(내가 고친 {len(pages)}개 페이지는 숨겼어요. 보려면 --me)")
    return bool(groups)


def freshness():
    command = ["pgrep", "-x", "Notion"] if sys.platform == "darwin" else ["tasklist", "/FI", "IMAGENAME eq Notion.exe", "/NH"]
    listed = subprocess.run(command, capture_output=True).stdout
    if not (listed.strip() if sys.platform == "darwin" else b"Notion.exe" in listed):
        print("⚠ 노션 앱이 꺼져 있어요. 켜야 최신 내용이 들어와요.")
    updated = dt.datetime.fromtimestamp(NOTION_DB.stat().st_mtime)
    print(f"노션 앱이 마지막으로 저장한 시각: {updated:%m-%d %H:%M}")


def unseen(state, mark):
    rows = state.execute("select n,edited,editor,page,page_title,kind,before,after from change where shown=0").fetchall()
    if mark:
        with state:
            state.executemany("update change set shown=1 where n=?", [(r[0],) for r in rows])
    return [r[1:] for r in rows]


def watch(state, args, root):
    print("지켜보는 중이에요. 끄려면 Ctrl+C")
    last = state.execute("select coalesce(max(n),0) from change").fetchone()[0]
    seen = None
    while True:
        stamp = NOTION_DB.stat().st_mtime_ns
        if stamp != seen:
            try:
                snap = Snapshot(NOTION_DB, root)
            except sqlite3.OperationalError:
                time.sleep(2)  # 앱이 저장하는 중이면 잠깐 뒤에 다시 읽어요
                continue
            seen = stamp
            update(state, snap, int(time.time() * 1000))
            rows = state.execute("select n,edited,editor,page,page_title,kind,before,after from change where n>?", (last,)).fetchall()
            if rows:
                last = max(r[0] for r in rows)
                render([r[1:] for r in rows], snap, args)
                sys.stdout.flush()
        time.sleep(args.every)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="노션 수정 기록")
    ap.add_argument("--since", help="30m, 3h, 2d, 2026-12-22")
    ap.add_argument("--page", help="제목에 이 말이 들어간 페이지만")
    ap.add_argument("--me", action="store_true", help="내가 고친 것도 보기")
    ap.add_argument("--full", action="store_true", help="줄이지 않고 모두 보기")
    ap.add_argument("--lines", type=int, default=5, help="묶음마다 보여줄 줄 수")
    ap.add_argument("--peek", action="store_true", help="봤다고 표시하지 않기")
    ap.add_argument("--watch", action="store_true", help="켜 두고 계속 보기")
    ap.add_argument("--every", type=int, default=10, help="--watch 확인 간격(초)")
    ap.add_argument("--setup", metavar="PAGE", help="지켜볼 맨 위 페이지의 제목이나 링크")
    args = ap.parse_args()
    if not NOTION_DB.exists():
        sys.exit(f"노션 앱의 캐시가 없어요: {NOTION_DB}")
    if args.setup:
        return setup(args.setup)
    root = configured_root()
    state = open_state(STATE_DB, root)
    if args.watch:
        try:
            watch(state, args, root)
        except KeyboardInterrupt:
            return

    now_ms = int(time.time() * 1000)
    snap = Snapshot(NOTION_DB, root)
    if not snap.blocks:
        sys.exit("정해 둔 페이지를 못 찾았어요. 노션 앱에서 한 번 열어 주세요.")
    first = update(state, snap, now_ms)
    freshness()
    if args.since or first:
        start = parse_since(args.since, now_ms) if args.since else now_ms - DAY_MS
        baseline = get_baseline(state)
        rows = state.execute("select edited,editor,page,page_title,kind,before,after from change where edited>=?", (start,)).fetchall()
        rows += last_edits(snap, start, baseline)
        if start < baseline:
            print(f"({dt.datetime.fromtimestamp(baseline / 1000):%m-%d %H:%M} 이전은 줄마다 마지막 수정만 남아 있어요)")
        found = render(rows, snap, args)
    else:
        found = render(unseen(state, not (args.peek or args.page)), snap, args)
    if not found:
        print("\n다른 사람이 새로 고친 건 없어요.")


if __name__ == "__main__":
    main()
