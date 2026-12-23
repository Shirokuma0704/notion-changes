"""가짜 노션 캐시로 하는 테스트. 실제 노션 내용은 쓰지 않아요.

  python -m unittest discover tests
"""
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import notion_changes as nc  # noqa: E402
import notion_md as md  # noqa: E402

ROOT, PAGE, OTHER = "root", "page", "other"
COLUMNS = ("id", "type", "properties", "content", "format", "parent_id", "alive",
           "last_edited_time", "last_edited_by_id", "collection_id")
T0 = 1_800_000_000_000


def title(text, *marks):
    return {"title": [[text, list(marks)] if marks else [text]]}


class FakeNotion:
    def __init__(self, path):
        self.path = path
        con = sqlite3.connect(path)
        con.executescript(f"""
            create table block({','.join(COLUMNS)});
            create table collection(id, parent_id, schema, name);
            create table notion_user(id, name);
            create table user_root(id);
            insert into notion_user values('me','나'),('kim','김동료');
            insert into user_root values('me');
        """)
        con.commit()
        con.close()
        self.put(ROOT, "page", title("우리 팀"), [PAGE])
        self.put(PAGE, "page", title("회의록"), ["a", "b", "c", "late"], ROOT)
        self.put("a", "text", title("첫 줄"), [], PAGE)
        self.put("b", "text", title("둘째 줄"), [], PAGE)
        self.put("c", "text", title("셋째 줄"), [], PAGE)
        self.put(OTHER, "page", title("남의 페이지"), ["x"])
        self.put("x", "text", title("보이면 안 되는 글"), [], OTHER)

    def run(self, sql, *values):
        con = sqlite3.connect(self.path)
        con.execute(sql, values)
        con.commit()
        con.close()

    def put(self, bid, kind, props, content=(), parent=None, edited=T0, fmt=None, collection=None, by="kim"):
        self.run("delete from block where id=?", bid)
        self.run(f"insert into block values({','.join('?' * len(COLUMNS))})", bid, kind, json.dumps(props),
                 json.dumps(list(content)), json.dumps(fmt or {}), parent, 1, edited, by, collection)

    def content(self, bid, ids):
        self.run("update block set content=? where id=?", json.dumps(ids), bid)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.db = self.folder / "notion.db"
        self.notion = FakeNotion(self.db)


class Changes(Base):
    def setUp(self):
        super().setUp()
        self.state = nc.open_state(self.folder / "state.db", ROOT)
        self.addCleanup(lambda: self.state.close())
        self.assertTrue(self.scan(T0))

    def scan(self, now=T0 + 5000):
        return nc.update(self.state, nc.Snapshot(self.db, ROOT), now)

    def found(self):
        self.scan()
        return sorted((r[4], r[5], r[6]) for r in nc.unseen(self.state, True))

    def test_nothing_changed(self):
        self.assertEqual(self.found(), [])

    def test_edit_shows_before_and_after(self):
        self.notion.put("a", "text", title("고친 줄"), [], PAGE, T0 + 1000)
        self.assertEqual(self.found(), [("edit", "첫 줄", "고친 줄")])
        self.assertEqual(self.found(), [])

    def test_add_and_nested_add(self):
        self.notion.put("n1", "bulleted_list", title("새 줄"), ["n2"], PAGE, T0 + 1000)
        self.notion.put("n2", "bulleted_list", title("안쪽 새 줄"), [], "n1", T0 + 1000)
        self.notion.content(PAGE, ["a", "b", "c", "late", "n1"])
        self.assertEqual(self.found(), [("add", "", "새 줄"), ("add", "", "안쪽 새 줄")])

    def test_delete(self):
        self.notion.run("update block set alive=0 where id='b'")
        self.assertEqual(self.found(), [("del", "둘째 줄", "")])

    def test_removed_row_is_a_delete_only_when_parent_dropped_it(self):
        self.notion.run("delete from block where id in ('b','c')")
        self.notion.content(PAGE, ["a", "c", "late"])  # c는 앱이 캐시에서 비운 것뿐이에요
        self.assertEqual(self.found(), [("del", "둘째 줄", "")])

    def test_late_content_is_not_an_add(self):
        self.notion.put("late", "text", title("늦게 받은 줄"), [], PAGE, T0 - 1000)
        self.assertEqual(self.found(), [("fill", "", "늦게 받은 줄")])

    def test_page_touched_without_text(self):
        self.notion.run("update block set last_edited_time=? where id=?", T0 + 1000, PAGE)
        self.assertEqual(self.found(), [("touch", "", "1")])

    def test_other_pages_are_ignored(self):
        self.notion.put("x", "text", title("바뀐 남의 글"), [], OTHER, T0 + 1000)
        self.assertEqual(self.found(), [])

    def test_new_root_starts_over(self):
        self.state.close()
        self.state = nc.open_state(self.folder / "state.db", OTHER)
        self.assertTrue(nc.update(self.state, nc.Snapshot(self.db, OTHER), T0))


class Markdown(Base):
    def convert(self, *blocks):
        ids = []
        for number, (kind, props, extra) in enumerate(blocks):
            ids.append(f"m{number}")
            self.notion.put(ids[-1], kind, props, extra.get("content", []), PAGE, fmt=extra.get("fmt"),
                            collection=extra.get("collection"))
        self.notion.content(PAGE, ids + ["gone"])
        text, missing = md.Notion(self.db, ROOT).markdown(PAGE)
        self.assertEqual(missing, 1)
        self.assertIn("여기 1줄은 노션 앱이 아직 받지 못했어요", text)
        return text

    def test_text_blocks(self):
        text = self.convert(
            ("sub_header", title("제목"), {}),
            ("text", {"title": [["굵게 ", [["b"]]], ["코드", [["c"]]], ["링크", [["a", "https://example.com"]]]]}, {}),
            ("numbered_list", title("하나"), {}), ("numbered_list", title("둘"), {}),
            ("to_do", {**title("할 일"), "checked": [["Yes"]]}, {}),
            ("code", {**title("a\nb"), "language": [["Python"]]}, {}))
        for expected in ("## 제목", "**굵게** `코드`[링크](https://example.com)", "1. 하나\n2. 둘", "- [x] 할 일",
                         "```python\na\nb\n```"):
            self.assertIn(expected, text)

    def test_table(self):
        self.notion.put("r1", "table_row", {"k1": [["이름"]], "k2": [["값"]]}, [], "m0")
        self.notion.put("r2", "table_row", {"k1": [["a|b"]], "k2": [["1\n2"]]}, [], "m0")
        fmt = {"table_block_column_order": ["k1", "k2"], "table_block_column_header": True}
        text = self.convert(("table", {}, {"content": ["r1", "r2"], "fmt": fmt}))
        self.assertIn("| 이름 | 값 |\n|---|---|\n| a\\|b | 1<br>2 |", text)

    def test_table_without_any_row(self):
        text = self.convert(("table", {}, {"content": [], "fmt": {"table_block_column_order": ["k1"]}}))
        self.assertNotIn("|---|", text)

    def test_database(self):
        schema = {"title": {"name": "이름", "type": "title"}, "s": {"name": "상태", "type": "status"}}
        self.notion.run("insert into collection values('db',?,?,?)", PAGE, json.dumps(schema), json.dumps([["할 일"]]))
        self.notion.put("card", "page", {**title("여러 줄\n제목"), "s": [["진행 중"]]}, [], "db")
        text = self.convert(("collection_view", {}, {"collection": "db"}))
        self.assertIn("| 제목 | 상태 |", text)
        self.assertRegex(text, r"\| \[여러 줄 제목\]\(.*\) \| 진행 중 \|")


class PageId(unittest.TestCase):
    def test_link_and_id(self):
        expected = "01234567-89ab-cdef-0123-456789abcdef"
        for text in ("https://app.notion.com/p/ADR-0123456789abcdef0123456789abcdef?pvs=25", expected):
            self.assertEqual(nc.find_page_id(text), expected)
        self.assertIsNone(nc.find_page_id("회의록"))


if __name__ == "__main__":
    unittest.main()
