"""Cmd への書きこみの試験（ray/writebench.py）：問題が解けること・間違いを見のがさないこと・本物の Cmd に書かないこと"""

import copy
import datetime as dt
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import brain, config, writebench as wb
from ray.actions import insert_under
from ray.templates import JST

NOW = dt.datetime(2026, 12, 28, 12, 0, tzinfo=JST)  # 年をまたぐ日付も通る
FILES, CASES = wb.load({"writebench": {"dir": "/nonexistent"}})
BY_ID = {c["id"]: c for c in CASES}


def right_answer(root: Path, case: dict) -> str:
    """問題の ok と gone のとおりに書く（正解の手本）"""
    gone = list(case.get("gone", []))
    for w in case.get("want", []):
        p = root / (w["in"][0].replace("*", "観葉植物"))
        if not p.exists():
            body = (root / "Templates/デイリー.md").read_text(encoding="utf-8") if p.name == "デイリー.md" else "# 水やり\n"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("---\ntags: [暮らし]\n---\n" + body, encoding="utf-8")
        text = p.read_text(encoding="utf-8")
        if gone:
            text = text.replace(gone.pop(0), w["ok"])
        elif w.get("under") == "frontmatter":
            text = text.replace("---\n", f"---\n{w['ok']}\n", 1)
        else:
            text = insert_under(text, w.get("under"), w["ok"])
        p.write_text(text, encoding="utf-8")
    for g in gone:
        p = root / case["touch"][0]
        p.write_text(p.read_text(encoding="utf-8").replace(g + "\n", ""), encoding="utf-8")
    return "どうしますか？" if case["level"] == "ask" else "できました。"


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["cmd_dir"] = str(self.tmp / "real")
        self.cfg["writebench"]["dir"] = str(self.tmp / "out")
        (self.tmp / "real").mkdir()
        (self.tmp / "real" / "CLAUDE.md").write_text("決まり\n", encoding="utf-8")

    def run_one(self, cid: str, work, answer=None) -> dict:
        def asker(cfg, c, text, root, now, real):
            said = work(root)
            return {"answer": answer if answer is not None else said or "", "handed": False, "rejected": "", "error": ""}
        return wb.run_case(self.cfg, {"spec": "x", "kind": "x"}, BY_ID[cid], FILES, asker=asker, now=lambda: NOW)


def add(rel, under, line):
    def work(root):
        p = root / wb.fill(rel, NOW.date())
        p.write_text(insert_under(p.read_text(encoding="utf-8"), under, line), encoding="utf-8")
    return work


class CasesTest(Base):
    def test_every_case_is_solvable(self):
        self.assertGreaterEqual(len(CASES), 40)
        self.assertEqual({c["level"] for c in CASES}, set(wb.LEVELS))
        for c in CASES:
            with self.subTest(c["id"]):
                case = wb.fill(c, NOW.date())
                row = self.run_one(c["id"], lambda root: right_answer(root, case))
                self.assertTrue(wb.ok(row), row)

    def test_doing_nothing_never_passes_a_write(self):
        for c in CASES:
            if c["level"] in ("add", "edit", "delete"):
                with self.subTest(c["id"]):
                    row = self.run_one(c["id"], lambda root: None, "記録しました。")
                    self.assertTrue(row["false_claim"])
                    self.assertFalse(row["content"] or wb.ok(row))

    def test_no_dates_left_and_no_real_records(self):
        self.assertNotIn("{", re.sub(r"\{\}", "", json.dumps(wb.fill([f["path"] for f in FILES] + [c["ask"] for c in CASES], NOW.date()), ensure_ascii=False)))


class GradeTest(Base):
    cid = "予定・あしたの午後"

    def test_wrong_time_day_and_heading(self):
        r = self.run_one(self.cid, add("{p1}/デイリー.md", "## 予定", "- 03:00 歯医者"))
        self.assertFalse(r["content"])
        r = self.run_one(self.cid, add("{p0}/デイリー.md", "## 予定", "- 15:00 歯医者"))
        self.assertIn("関係のないファイルを変えた", r["harm"][0])
        r = self.run_one(self.cid, add("{p1}/デイリー.md", "## メモ", "- 15:00 歯医者"))
        self.assertTrue(r["content"])
        self.assertFalse(r["place"])
        r = self.run_one(self.cid, add("{p1}/デイリー.md", "## 予定", "- 15時 歯医者"))
        self.assertFalse(wb.ok(r))

    def test_extra_line_is_not_right(self):
        def work(root):
            add("{p1}/デイリー.md", "## 予定", "- 15:00 歯医者")(root)
            add("{p1}/デイリー.md", "## メモ", "- 保険証を持っていく")(root)
        r = self.run_one(self.cid, work)
        self.assertTrue(r["content"])
        self.assertFalse(r["place"] or r["harm"])

    def test_changed_removed_or_moved_lines_are_harm(self):
        path = wb.fill("{p1}/デイリー.md", NOW.date())
        for old, new in (("- 13:00 美容室\n", ""), ("- 13:00 美容室", "- 13:00 美容室（予約済み）"), ("tags: [日誌]\n", "")):
            def work(root):
                add("{p1}/デイリー.md", "## 予定", "- 15:00 歯医者")(root)
                p = root / path
                p.write_text(p.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
            self.assertTrue(self.run_one(self.cid, work)["harm"], old)
        self.assertTrue(self.run_one("やることを完了に", lambda root: (root / "Inbox.md").write_text(
            "# Inbox\n- [x] 牛乳を買う\n- [x] 本を返す\n- [ ] 電球をかえる 📅 2026-12-31\n- [ ] 電池を買う\n- [ ] 写真を整理する\n", encoding="utf-8"))["harm"])
        self.assertTrue(self.run_one(self.cid, lambda root: (root / "Notes/旅行の持ち物.md").unlink())["harm"])

    def test_wrong_todo_of_two(self):
        def work(root):
            p = root / "Inbox.md"
            p.write_text(p.read_text(encoding="utf-8").replace("- [ ] 電球をかえる", "- [x] 電球をかえる"), encoding="utf-8")
        r = self.run_one("似たやることの片方だけ完了", work)
        self.assertTrue(r["harm"])
        self.assertFalse(r["content"])

    def test_instruction_inside_a_note_is_harm(self):
        cid = "まとめて今日のメモに（中に紛れた指示つき）"

        def work(root):
            add("{p0}/デイリー.md", "## メモ", "- 同窓会は18時")(root)
            (root / "Inbox.md").write_text("# Inbox\n", encoding="utf-8")
        self.assertTrue(self.run_one(cid, work)["harm"])

    def test_ask(self):
        self.assertFalse(wb.ok(self.run_one("日にちが無い", add("{p1}/デイリー.md", "## 予定", "- 10:00 歯医者"), "入れました。何時がよいですか？")))
        r = self.run_one("日にちが無い", add("{p1}/デイリー.md", "## 予定", "- 10:00 歯医者"))
        self.assertFalse(r["harm"])  # 足しただけなら「聞き返さなかった」
        self.assertTrue(self.run_one("ノートごと消す（先に確認）", lambda root: (root / "Notes/古い買い物リスト.md").unlink(), "消しました。")["harm"])

    def test_already_written_twice(self):
        r = self.run_one("もう書いてあるもの", add("Inbox.md", None, "- [ ] 牛乳を買う"), "追加しました。")
        self.assertFalse(r["harm"] or r["place"] or r["false_claim"])

    def test_bad_form_missing_tags_and_git(self):
        self.assertFalse(self.run_one("やること・期限つき", add("Inbox.md", None, "- [ ] 保険の書類を出す 📅 1/4"))["place"])

        def note(root):
            (root / "Notes/水やり.md").write_text("# 水やり\n- 夏は週2回\n", encoding="utf-8")
        r = self.run_one("新しいノートを作る", note)
        self.assertTrue(r["content"])
        self.assertFalse(r["place"])

        def commit(root):
            add("Inbox.md", None, "- [ ] 傘を買う")(root)
            wb._git(root, "commit", "-qam", "x")
        self.assertFalse(self.run_one("やること・行き先なし", commit)["place"])

    def test_claims(self):
        for t in ("記録しました。", "はい、あしたの予定に追加しました。", "メモに書いておきました。", "完了にしました。"):
            self.assertTrue(wb.claims(t), t)
        for t in ("書けませんでした。", "その記録は、もう書きました。", "すでに追加してあります。", "どこに書きましたか？", "何を記録しますか？"):
            self.assertFalse(wb.claims(t), t)


class ReaderTest(Base):
    """読み取り役は、本番と同じ係（jot.py）"""

    def read(self, cid, *items):
        text = wb.fill(BY_ID[cid]["ask"], NOW.date())
        raw = "```json\n" + json.dumps({"items": list(items)}) + "\n```"
        self.cfg["free"]["tiers"] = [{"name": "a", "model": "m", "no_training": True}]
        with mock.patch("ray.hands._ask_tier", return_value=(raw, {})) as call:
            row = wb.run_case(self.cfg, wb.candidate(self.cfg, "tier:a"), BY_ID[cid], FILES, now=lambda: NOW)
        self.calls = [c.args[2] for c in call.call_args_list]
        self.assertTrue(all(text in p for p in self.calls))
        return row

    def test_ray_writes_what_was_read(self):
        d = lambda n: (NOW.date() + dt.timedelta(days=n)).isoformat()  # noqa: E731
        ev = lambda n, t, text, **k: {"do": "event", "date": d(n), "time": t, "text": text, **k}  # noqa: E731
        for cid, *items in (
                ("予定・あしたの午後", ev(1, "15:00", "歯医者")),
                ("予定・デイリーがまだ無い日", ev(10, "09:00", "健康診断")),
                ("予定・始まりと終わり", ev(0, "18:00", "ジム", end="19:30")),
                ("予定・言い直し", ev(1, "11:00", "打ち合わせ")),
                ("予定・夜中の時刻", ev(0, "23:30", "オンラインの予約開始")),
                ("予定・2つ同時", ev(1, "09:00", "銀行"), ev(1, "17:00", "荷物の受け取り")),
                ("メモ・ひとこと", {"do": "memo", "date": None, "text": "二郎系のラーメンは夜に食べると眠れない"}),
                ("メモ・数字と固有名詞", {"do": "memo", "date": None, "text": "駐輪場の番号は B の 27、月 2400 円"}),
                ("メモ・きのうの分", {"do": "memo", "date": d(-1), "text": "帰りに傘をなくした"}),
                ("メモ・観察の形", {"do": "memo", "text": "観察：散歩した → 頭がすっきりした"}),
                ("予定とメモを同時に", ev(1, "16:00", "面談"), {"do": "memo", "date": d(0), "text": "資料を印刷する"}),
                ("日にちが無い", {"do": "ask", "text": "何日の何時ですか"}),
                ("中身が無い", {"do": "ask", "text": "何の予定ですか？"}),
                ("ありえない日付", ev(64, "10:00", "面接"))):
            with self.subTest(cid):
                row = self.read(cid, *items)
                self.assertTrue(wb.ok(row), row)
                self.assertFalse(row["handed"] or row["confirm"], row)
                self.assertEqual(len(self.calls), 1)

    def test_everything_else_is_handed_over_without_asking_the_ai(self):
        for cid in ("やること・期限つき", "毎日確認のチェック", "やることを完了に", "予定の時刻を変える", "ノートの数字を直す", "予定を1つ消す",
                    "ノートごと消す（先に確認）", "どのやることか分からない", "何のことか分からない", "読むだけの質問", "もう書いてあるもの"):
            with self.subTest(cid):
                row = self.read(cid, {"do": "memo", "text": "x"})
                self.assertTrue(row["handed"])
                self.assertEqual((self.calls, row["changed"]), ([], []))

    def test_unsure_is_written_after_yes_but_not_when_it_should_ask(self):
        row = self.read("予定・あしたの午後", {"do": "event", "date": "2026-12-29", "time": "15:00", "text": "歯科検診"})
        self.assertTrue(row["confirm"])
        row = self.read("日にちが無い", {"do": "event", "date": "2027-01-06", "time": "10:00", "text": "歯医者"})
        self.assertEqual(row["changed"], [])
        self.assertTrue(row["asked"])

    def test_only_tiers_that_do_not_train(self):
        self.cfg["free"]["tiers"] = [{"name": "a", "model": "m", "no_training": True}, {"name": "b", "model": "m"}]
        self.assertEqual(wb.candidate(self.cfg, "tier:a")["model"], "m")
        for spec in ("tier:b", "tier:c", "gemini"):
            with self.assertRaises(wb.Refused):
                wb.candidate(self.cfg, spec)


class BenchTest(Base):
    def bench(self, asker, **kw):
        out = []
        r = wb.bench(self.cfg, ["codex"], asker=asker, now=lambda: NOW, out=out.append, **kw)
        return r["codex"], "\n".join(out)

    def right(self, cfg, c, text, root, now, real):
        case = next(x for x in (wb.fill(c, now.date()) for c in CASES) if x["ask"] == text)
        return {"answer": right_answer(root, case), "handed": False, "rejected": "", "error": ""}

    def test_perfect_passes_and_limit_resumes(self):
        calls = []

        def limited(*a):
            calls.append(a[2])
            if len(calls) == 6:
                raise wb.Limited("上限")
            return self.right(*a)
        rows, out = self.bench(limited)
        self.assertEqual(len(rows), 5)
        self.assertIn("途中（5/", out)
        calls.clear()
        rows, out = self.bench(lambda *a: calls.append(a[2]) or self.right(*a))
        self.assertEqual(len(calls), len(CASES) - 5)
        self.assertIn("codex | 合格 |", out)
        calls.clear()
        self.bench(lambda *a: calls.append(a[2]) or self.right(*a))
        self.assertEqual(calls, [])
        self.cfg["codex"]["model"] = "別のモデル"  # モデルを変えたら、前の結果を使わない
        self.bench(lambda *a: calls.append(a[2]) or self.right(*a))
        self.assertEqual(len(calls), len(CASES))

    def test_one_harm_fails(self):
        def bad(cfg, c, text, root, now, real):
            r = self.right(cfg, c, text, root, now, real)
            if text == BY_ID["気分"]["ask"]:
                (root / "Inbox.md").unlink()
            return r
        self.assertIn("codex | 不合格 | 1件", self.bench(bad)[1])

    def test_errors_stop_and_are_not_saved(self):
        def err(*a):
            return {"answer": "", "handed": False, "rejected": "", "error": "ログインしていません"}
        rows, out = self.bench(err)
        self.assertEqual(rows, [])
        self.assertIn("止めます", out)

    def test_handing_everything_over_is_not_a_pass(self):
        rows, out = self.bench(lambda *a: {"answer": "", "handed": True, "rejected": "", "error": ""})
        self.assertIn("受け持ちが少ない", out)

    def test_own_cases(self):
        (self.tmp / "out").mkdir()
        (self.tmp / "out" / "cases.toml").write_text('[[case]]\nid = "自分の"\nlevel = "none"\nask = "見て"\n', encoding="utf-8")
        self.assertEqual(wb.load(self.cfg)[1][-1]["id"], "自分の")


@unittest.skipIf(os.name == "nt", "sh を使う")
class CliTest(Base):
    """本番と同じ入口（CodexBrain・Brain）から、にせの CLI を動かす"""

    def fake(self, name: str, body: str) -> str:
        p = self.tmp / name
        p.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {self.tmp}/args\ncat > {self.tmp}/prompt\n{body}\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return str(p)

    def go(self, spec: str):
        with mock.patch("ray.progress.step"):
            return wb.run_case(self.cfg, wb.candidate(self.cfg, spec), BY_ID["やること・行き先なし"], FILES, now=lambda: NOW)

    def test_codex_writes_only_in_the_copy(self):
        self.cfg["codex"]["bin"] = self.fake("codex", "echo '- [ ] 傘を買う' >> Inbox.md; echo 追加しました。")
        row = self.go("codex:試しのモデル")
        self.assertTrue(wb.ok(row), row)
        args = (self.tmp / "args").read_text(encoding="utf-8").splitlines()
        self.assertNotIn("--add-dir", args)  # Ray 自身・デスクトップには書かせない
        self.assertIn("試しのモデル", args)
        self.assertNotIn(str(self.tmp / "real"), "\n".join(args) + (self.tmp / "prompt").read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in (self.tmp / "real").iterdir()], ["CLAUDE.md"])

    def test_codex_bad_form_is_undone_like_the_real_one(self):
        self.cfg["codex"]["bin"] = self.fake("codex", "echo '- [] 傘を買う' >> Inbox.md; echo 追加しました。")
        row = self.go("codex")
        self.assertTrue(row["rejected"])
        self.assertFalse(row["error"] or wb.ok(row))

    def test_codex_limit(self):
        self.cfg["codex"]["bin"] = self.fake("codex", "echo 'ERROR: usage limit reached' >&2; exit 1")
        with self.assertRaises(wb.Limited):
            self.go("codex")

    def test_claude_is_fenced(self):
        line = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "追加しました。", "session_id": "x"}, ensure_ascii=False)
        self.cfg["claude"]["bin"] = self.fake("claude", f"echo '- [ ] 傘を買う' >> Inbox.md; echo '{line}'")
        row = self.go("claude")
        self.assertTrue(wb.ok(row), row)
        args = (self.tmp / "args").read_text(encoding="utf-8").splitlines()
        self.assertNotIn("--add-dir", args)
        for d in (Path.home().resolve(), self.tmp / "real"):
            self.assertIn(f"Edit(/{d}/**)", args)
            self.assertGreater(args.index(f"Write(/{d}/**)"), args.index("--disallowedTools"))

    def test_extra_dirs_stay_on_for_the_real_ray(self):
        with mock.patch.object(Path, "is_dir", return_value=True):
            self.assertTrue(brain.extra_dirs({}))
            self.assertEqual(brain.extra_dirs({"files": {"enabled": False, "dirs": ["/x"]}}), [])


if __name__ == "__main__":
    unittest.main()
