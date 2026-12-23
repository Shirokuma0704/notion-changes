"""노션 페이지를 마크다운 파일로 바꿔요.

노션 데스크톱 앱의 캐시(notion.db)를 읽기 전용으로 열어요. 네트워크는 쓰지 않아요.

  python notion_md.py --list            페이지 목록 (최근 수정순)
  python notion_md.py ADR               제목에 ADR이 들어간 페이지를 md로
  python notion_md.py ADR PRD           여러 페이지
  python notion_md.py --all             내용이 있는 페이지 전부
"""
import argparse
import datetime as dt
import json
import pathlib
import re
import sqlite3
import sys

sys.dont_write_bytecode = True
from notion_changes import NOTION_DB, Snapshot, configured_root, find_page_id, loads, read_config, rich_text  # noqa: E402

SITE = "https://app.notion.com"
INDENT = "    "
MAX_MATCHES = 5
HEADINGS = {"header": "#", "sub_header": "##", "sub_sub_header": "###", "header_4": "####"}
LISTS = {"bulleted_list", "numbered_list", "to_do", "toggle"}
WRAPPERS = {"column_list", "column", "transclusion_container", "transclusion_reference"}
COMPUTED = {"created_by", "created_time", "last_edited_by", "last_edited_time", "formula", "rollup", "button"}


def page_url(pid):
    return f"{SITE}/p/{pid.replace('-', '')}"


def stamp(ms):
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


class Notion:
    def __init__(self, path, root):
        self.snap = Snapshot(path, root)  # 페이지를 고르는 규칙은 수정 기록 도구와 같아요
        con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            self.raw = {r[0]: (loads(r[1], {}), loads(r[2], {}), r[3]) for r in con.execute(
                "select id,properties,format,collection_id from block") if r[0] in self.snap.blocks}
            self.collections = {r[0]: (rich_text(loads(r[1], []), {}, {}), loads(r[2], {})) for r in
                                con.execute("select id,name,schema from collection")}
        finally:
            con.close()
        self.rows = {}
        for bid, b in self.snap.blocks.items():
            if b["type"] == "page" and b["alive"] and b["parent"] in self.collections:
                self.rows.setdefault(b["parent"], []).append(bid)

    def title(self, pid):
        return " ".join((self.snap.titles.get(pid) or "").split()) or "제목 없음"

    def pages(self):
        found = [i for i, b in self.snap.blocks.items() if b["type"] == "page" and b["alive"]]
        return sorted(found, key=lambda i: -self.snap.blocks[i]["edited"])

    # ---- 글자 ----
    def inline(self, parts):
        out = []
        for part in parts or []:
            text, marks = str(part[0]), part[1] if len(part) > 1 else []
            keys = {m[0] for m in marks}
            link = next((m[1] for m in marks if m[0] == "a" and len(m) > 1), None)
            if text == "‣":
                target = next((m[1] for m in marks if m[0] == "p"), None)
                text = rich_text([part], self.snap.names, self.snap.titles)
                if target:
                    text = f"{text}({page_url(target)})"
            elif "e" in keys:
                text = "$" + str(next(m[1] for m in marks if m[0] == "e")) + "$"
            elif text.strip():
                core = text.strip()
                left, right = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
                if "c" in keys:
                    fence = "``" if "`" in core else "`"
                    core = f"{fence} {core} {fence}" if fence == "``" else f"`{core}`"
                for key, sign in (("i", "*"), ("b", "**"), ("s", "~~")):
                    if key in keys:
                        core = sign + core + sign
                if link:
                    core = f"[{core}]({SITE + link if link.startswith('/') else link})"
                text = left + core + right
            out.append(text)
        return "".join(out)

    def cell(self, parts):
        return self.inline(parts).replace("|", "\\|").replace("\n", "<br>").strip()

    # ---- 블록 ----
    def children(self, bid):
        """[(종류, 줄 목록)]. 앱이 못 받은 줄은 조용히 빼지 않고 자리를 표시해요."""
        out, missing, number = [], 0, 0

        def flush():
            nonlocal missing
            if missing:
                out.append(("missing", [f"> ⚠ 여기 {missing}줄은 노션 앱이 아직 받지 못했어요."]))
                missing = 0

        for child in self.snap.blocks[bid]["content"]:
            block = self.snap.blocks.get(child)
            if block is None:
                missing += 1
                continue
            flush()
            if not block["alive"]:
                continue
            number = number + 1 if block["type"] == "numbered_list" else 0
            lines = self.block(child, block["type"], number)
            if lines:
                out.append((block["type"], lines))
        flush()
        return out

    def join(self, items):
        lines, previous = [], None
        for kind, part in items:
            if lines and not (kind == previous and kind in LISTS | {"page"}):
                lines.append("")
            lines += part
            previous = kind
        return lines

    def block(self, bid, kind, number):
        props, fmt, collection = self.raw[bid]
        text = self.inline(props.get("title"))
        if kind == "page":
            return [f"- 📄 [{self.title(bid)}]({page_url(bid)})"]
        if kind == "divider":
            return ["---"]
        if kind == "table_of_contents":
            return []
        if kind == "code":
            code = rich_text(props.get("title"), self.snap.names, self.snap.titles)
            language = rich_text(props.get("language"), {}, {}).lower()
            fence = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`{3,}", code)), default=0))
            return [fence + ("" if language == "plain text" else language), *code.split("\n"), fence]
        if kind == "equation":
            return ["$$", rich_text(props.get("title"), {}, {}), "$$"]
        if kind == "table":
            return self.table(bid, fmt)
        if kind in ("collection_view", "collection_view_page"):
            return self.database(collection or (fmt.get("collection_pointer") or {}).get("id"))
        if kind in ("image", "file", "video", "pdf", "audio", "embed", "bookmark"):
            source = rich_text(props.get("source") or props.get("link"), {}, {})
            label = " ".join(x for x in (kind, self.inline(props.get("caption")) or text) if x)
            return [f"[{label}]({source})" if source.startswith("http") else f"[{label}]"]

        inner = self.join(self.children(bid))
        lines = text.split("\n") if text else []
        if kind in WRAPPERS:
            return inner
        if kind in HEADINGS:
            head = [f"{HEADINGS[kind]} {' '.join(lines)}"] if lines else []
            return head + ([""] if head and inner else []) + inner
        if kind in LISTS:
            mark = {"bulleted_list": "- ", "numbered_list": f"{number}. ", "toggle": "- ▸ ",
                    "to_do": "- [x] " if rich_text(props.get("checked"), {}, {}) == "Yes" else "- [ ] "}[kind]
            lines = lines or [""]
            nested = [INDENT + x if x else "" for x in inner]
            if inner and not re.match(r"(- |\d+\. )", inner[0]):
                nested = [""] + nested
            return [mark + lines[0]] + [INDENT + x for x in lines[1:]] + nested
        if kind in ("quote", "callout"):
            icon = fmt.get("page_icon", "") if kind == "callout" else ""
            if icon and (icon.startswith("/") or icon.startswith("http")):
                icon = ""
            if icon:
                lines = [f"{icon} {lines[0]}" if lines else icon] + lines[1:]
            body = lines + ([""] if lines and inner else []) + inner
            return [("> " + x).rstrip() for x in body]
        if not lines and not inner:
            return [] if kind == "text" else [f"[{kind}]"]
        return lines + ([""] if lines and inner else []) + [INDENT + x if x and kind == "text" else x for x in inner]

    def table(self, bid, fmt):
        ids = self.snap.blocks[bid]["content"]
        have = [i for i in ids if i in self.raw and self.snap.blocks[i]["alive"]]
        missing = sum(1 for i in ids if i not in self.raw)
        order = fmt.get("table_block_column_order") or (list(self.raw[have[0]][0]) if have else [])
        rows = [[self.cell(self.raw[i][0].get(k)) for k in order] for i in have]
        if not fmt.get("table_block_column_header"):
            rows.insert(0, [""] * len(order))
        out = self.grid(rows) if order and have else []
        if missing:
            out += ([""] if out else []) + [f"> ⚠ 이 표의 {missing}줄은 노션 앱이 아직 받지 못했어요."]
        return out

    @staticmethod
    def grid(rows):
        lines = ["| " + " | ".join(r) + " |" for r in rows]
        return lines[:1] + ["|" + "---|" * len(rows[0])] + lines[1:]

    def database(self, cid):
        name, schema = self.collections.get(cid, ("", {}))
        if not schema:
            return ["[데이터베이스: 노션 앱이 아직 받지 못했어요]"]
        ids = sorted(self.rows.get(cid, []), key=lambda i: -self.snap.blocks[i]["edited"])
        keys = [k for k, v in schema.items() if v.get("type") not in COMPUTED and k != "title"
                and any(self.raw[i][0].get(k) for i in ids)]
        rows = [["제목"] + [schema[k].get("name", k).replace("|", "\\|") for k in keys]]
        for i in ids:
            title = self.title(i).replace("|", "\\|")
            rows.append([f"[{title}]({page_url(i)})"] + [self.cell(self.raw[i][0].get(k)) for k in keys])
        head = [f"**{name or '데이터베이스'}** (받아 둔 {len(ids)}개)", ""]
        return head + (self.grid(rows) if ids else ["(비어 있거나 아직 받지 못했어요)"])

    def properties(self, pid):
        schema = self.collections.get(self.snap.blocks[pid]["parent"], ("", {}))[1]
        props = self.raw[pid][0]
        return [f"- {schema[k].get('name', k)}: {self.inline(props[k])}" for k in schema
                if k != "title" and props.get(k) and schema[k].get("type") not in COMPUTED]

    def markdown(self, pid):
        block = self.snap.blocks[pid]
        missing = self.snap.missing(pid)
        head = ["---", "title: " + json.dumps(self.title(pid), ensure_ascii=False), f"url: {page_url(pid)}",
                f"edited: {stamp(block['edited'])}", f"editor: {self.snap.names.get(block['editor']) or '알 수 없음'}",
                f"missing_lines: {missing}", "---", "", f"# {self.title(pid)}", ""]
        details = self.properties(pid)
        return "\n".join(head + details + ([""] if details else []) + self.join(self.children(pid))) + "\n", missing


def filename(title, pid, taken):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title)
    name = " ".join(name.split()).strip(". ")[:80] or "제목 없음"
    if name.lower() in taken:
        name += f" ({pid.replace('-', '')[-6:]})"
    taken.add(name.lower())
    return name + ".md"


def pick(notion, word):
    """그 말이 제목에 들어간 페이지 전부. 너무 많으면 제목이 똑같은 것만 골라요."""
    pages = notion.pages()
    pid = find_page_id(word)
    if pid:
        return [p for p in pages if p == pid]
    found = [p for p in pages if word.lower() in notion.title(p).lower()]
    exact = [p for p in found if notion.title(p).lower() == word.lower()]
    return exact if exact and len(found) > MAX_MATCHES else found


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="노션 페이지를 md로")
    ap.add_argument("pages", nargs="*", help="제목의 일부, 노션 링크, 페이지 id")
    ap.add_argument("--all", action="store_true", help="내용이 있는 페이지 전부")
    ap.add_argument("--list", action="store_true", help="페이지 목록만 보기")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path(read_config().get("out", "notion-md")),
                    help="저장할 폴더 (기본: 설정의 out, 없으면 ./notion-md)")
    args = ap.parse_args()
    if not NOTION_DB.exists():
        sys.exit(f"노션 앱의 캐시가 없어요: {NOTION_DB}")
    notion = Notion(NOTION_DB, configured_root())

    def line(pid):
        block, missing = notion.snap.blocks[pid], notion.snap.missing(pid)
        note = f"  (못 받은 줄 {missing})" if missing else ""
        return f"{stamp(block['edited'])[5:]}  {notion.title(pid)}{note}"

    if args.list or not (args.pages or args.all):
        shown = [p for w in args.pages for p in pick(notion, w)] if args.pages else notion.pages()
        print("\n".join(line(p) for p in shown if notion.snap.blocks[p]["content"]))
        return
    if args.all:
        chosen = [p for p in notion.pages() if notion.snap.blocks[p]["content"]]
    else:
        chosen = []
        for word in args.pages:
            found = pick(notion, word)
            if not found:
                print(f"'{word}' 페이지를 못 찾았어요. --list 로 제목을 확인해 주세요.")
            elif len(found) > MAX_MATCHES:
                print(f"'{word}'에 맞는 페이지가 {len(found)}개예요. 더 정확히 적어 주세요:")
                print("\n".join("  " + line(p) for p in found[:15]))
            else:
                chosen += [p for p in found if p not in chosen]
    if not chosen:
        sys.exit(1)

    args.out.mkdir(parents=True, exist_ok=True)
    taken = set()
    for pid in chosen:
        text, missing = notion.markdown(pid)
        path = args.out / filename(notion.title(pid), pid, taken)
        path.write_text(text, encoding="utf-8", newline="\n")
        note = f"  ⚠ 못 받은 줄 {missing}: 노션 앱에서 한 번 열고 다시 실행" if missing else ""
        print(f"{path}  ({len(text):,}자){note}")
        if not args.all:  # 필요한 부분만 골라 읽을 수 있게 제목과 줄 번호를 보여줘요
            fenced = False
            for number, row in enumerate(text.split("\n"), 1):
                if row.startswith("```"):
                    fenced = not fenced
                elif not fenced and re.match(r"#{1,3} ", row):
                    print(f"  {number:>5}  {row}")


if __name__ == "__main__":
    main()
