import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import actions, routine
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

JST = dt.timezone(dt.timedelta(hours=9))
WEATHER = {"place": "横浜", "date": "2026-11-27", "max": 15, "min": 7, "pop": 60, "title": "横浜の天気",
           "hours": [{"time": f"{h:02d}:00", "temp": 10, "pop": 60 if h == 15 else 0, "sky": "くもり"} for h in range(24)]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "Inbox.md").write_text("# Inbox\n- [ ] 資料を送る 📅 2026-11-28\n", encoding="utf-8")
        self.daily = self.root / "2026" / "11" / "27" / "デイリー.md"
        self.daily.parent.mkdir(parents=True)
        self.daily.write_text("## 予定\n- 10:00 会議\n- 19:00 飲み会\n## メモ\n", encoding="utf-8")
        self.c = cfg(cmd_dir=str(self.root))
        self.c["actions"] = {"enabled": True, "push": False}
        self.c["reminders"] = {"path": str(self.root / "reminders.json")}  # 本物の ~/.ray は使わない
        self.t =[dt.datetime(2026, 11, 27, 7, 0, tzinfo=JST)]
        self.idle = [10.0]
        self.clock = [0.0]
        self.s = FakeSpeaker()
        self.b = FakeBrain(["Claude の答え"])
        self.logs = []
        self.a = Assistant(self.c, self.b, self.s, StateHub(), log=lambda c, q, ans, extra=None: self.logs.append((q, ans, extra)),
                           clock=lambda: self.clock[0])
        self.a.actions = actions.Actions(self.c, now=lambda: self.t[0], pull=lambda r: None, push=lambda *x: None)
        self.r = routine.Routine(self.c, self.a, now=lambda: self.t[0], idle=lambda: self.idle[0],
                                 state=routine.State(self.root / "state.json"), clock=lambda: self.clock[0])
        self.a.routine = self.r
        self.patch = mock.patch("ray.visuals.weather", return_value=WEATHER)
        self.patch.start()
        visuals_today = mock.patch("ray.visuals.today", return_value=dt.date(2026, 11, 27))
        visuals_today.start()
        self.addCleanup(visuals_today.stop)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def at(self, h, m=0):
        self.t[0] = self.t[0].replace(hour=h, minute=m)


class MorningTest(Base):
    def test_brief_once_when_present_then_asks_sleep(self):
        self.idle[0] = 999                       # 机にいない：話さない
        self.assertIsNone(self.r.tick())
        self.idle[0] = 5
        self.assertEqual(self.r.tick(), "morning")
        said = " ".join(self.s.said)
        self.assertIn("最高15度、最低7度です。15時ごろに、雨の確率が60パーセントになります。傘を持っていくと安心です。", said)
        self.assertIn("今日の予定は2つです。", said)
        self.assertIn("期限が3日以内のやることは1つです。いちばん近いのは、資料を送るです。", said)
        self.assertIn(routine.SLEEP_Q, said)
        self.assertEqual(self.b.calls, [])        # Claude は呼ばない
        self.assertEqual(self.a.expect[0], "sleep")
        self.assertNotEqual(self.r.tick(), "morning")  # 同じ日は1回だけ
        # 答え（ボタンで答えた）→ 記録
        self.a.handle_text("2時に寝て8時に起きた")
        self.assertIn("- 睡眠 2:00-8:00 6時間", self.daily.read_text(encoding="utf-8"))
        self.assertEqual(self.b.calls, [])

    def test_not_outside_hours_and_remembered_after_restart(self):
        self.at(12)
        self.assertIsNone(self.r.tick())
        self.at(7)
        self.r.tick()
        again = routine.Routine(self.c, self.a, now=lambda: self.t[0], idle=lambda: 1, state=routine.State(self.root / "state.json"))
        self.assertNotEqual(again.tick(), "morning")

    def test_no_sleep_question_when_already_written(self):
        self.daily.write_text("## メモ\n- 睡眠 1:00-7:00 6時間\n", encoding="utf-8")
        self.r.tick()
        self.assertNotIn(routine.SLEEP_Q, " ".join(self.s.said))
        self.assertIsNone(self.a.expect)

    def test_ohayo_gives_brief_without_claude(self):
        self.a.handle_text("おはよう")
        self.assertIn("今日の予定は2つです。", " ".join(self.s.said))
        self.assertEqual(self.b.calls, [])

    def test_answer_that_is_not_an_answer_goes_on_normally(self):
        self.r.tick()
        self.a.handle_text("家計の残りはいくら？")
        self.assertEqual(len(self.b.calls), 1)
        self.assertIsNone(self.a.expect)


class CreateDailyTest(Base):
    TEMPLATE = "## 思いついたこと\n- \n## 予定\n\n## メモ\n- 観察：\n"

    def setUp(self):
        super().setUp()
        self.daily.unlink()
        self.daily.parent.rmdir()
        self.template = self.root / "Templates" / "デイリー.md"
        self.template.parent.mkdir()
        self.template.write_text(self.TEMPLATE, encoding="utf-8")
        self.pushed = []
        self.a.actions.push = lambda c, p, m: self.pushed.append((p, m))

    def test_morning_creates_then_asks_sleep_and_records(self):
        self.assertEqual(self.r.tick(), "morning")
        self.assertEqual(self.daily.read_text(encoding="utf-8"), "---\ntags: [日誌]\n---\n" + self.TEMPLATE)
        self.assertEqual(self.pushed, [(self.daily, "Ray：デイリーを作成 2026-11-27")])
        self.assertIn(routine.SLEEP_Q, " ".join(self.s.said))
        self.a.handle_text("2時に寝て8時に起きた")
        self.assertIn("- 睡眠 2:00-8:00 6時間", self.daily.read_text(encoding="utf-8"))
        self.assertEqual(self.b.calls, [])

    def test_record_without_morning_creates_daily(self):
        """朝のまとめが無かった日の気分は、AI に回って書かれなかった（2026-12-29）"""
        self.a.handle_text("気分は3って記録して")
        self.assertIn("- 気分 3/5", self.daily.read_text(encoding="utf-8"))
        self.assertEqual(self.b.calls, [])

    def test_ohayo_creates_once(self):
        self.a.handle_text("おはよう")
        self.a.handle_text("おはよう")
        self.assertTrue(self.daily.is_file())
        self.assertEqual(len(self.pushed), 1)

    def test_keeps_daily_that_arrives_by_pull(self):
        def pull(root):
            self.daily.parent.mkdir(parents=True)
            self.daily.write_text("iPhone で書いた\n", encoding="utf-8")
        self.a.actions.pull = pull
        self.r.tick()
        self.assertEqual(self.daily.read_text(encoding="utf-8"), "iPhone で書いた\n")
        self.assertEqual(self.pushed, [])

    def test_not_created_when_off_or_template_broken_but_still_speaks(self):
        self.template.write_text("## 予定\n", encoding="utf-8")
        self.a.handle_text("おはよう")
        self.assertFalse(self.daily.exists())
        self.template.write_text(self.TEMPLATE, encoding="utf-8")
        self.c.setdefault("routine", {})["create_daily"] = False
        self.a.handle_text("おはよう")
        self.assertFalse(self.daily.exists())
        self.assertIn("最高15度", " ".join(self.s.said))

    def test_write_error_does_not_stop_brief(self):
        with mock.patch.object(self.a.actions, "ensure_daily", side_effect=OSError("disk")):
            self.assertEqual(self.r.tick(), "morning")
        self.assertIn("最高15度", " ".join(self.s.said))


class RemindTest(Base):
    def setUp(self):
        super().setUp()
        self.r.state.mark("2026-11-27", "morning")

    def test_reminds_ten_minutes_before_once(self):
        self.at(9, 45)
        self.assertIsNone(self.r.tick())
        self.at(9, 52)
        self.assertEqual(self.r.tick(), "remind")
        self.assertEqual(self.s.said[-1], "あと8分で、10時から、会議です。")
        self.assertIsNone(self.r.tick())          # 同じ予定は1回だけ
        self.at(10, 5)
        self.assertIsNone(self.r.tick())          # 始まったら言わない

    def test_waits_while_away_or_busy(self):
        self.at(9, 55)
        self.idle[0] = 999
        self.assertIsNone(self.r.tick())
        self.idle[0] = 1
        self.a.busy.set()
        self.assertIsNone(self.r.tick())
        self.a.busy.clear()
        self.assertEqual(self.r.tick(), "remind")

    def test_pushes_to_phone_even_when_away(self):
        class P:
            ready = True
            def __init__(self): self.sent = []
            def notify(self, title, body, url="/chat", tag=""):
                self.sent.append(body)
                return 1
        self.a.push = P()
        self.at(9, 52)
        self.idle[0] = 999                         # 机にいない：声は出さず、通知だけ届く
        n = len(self.s.said)
        self.assertEqual(self.r.tick(), "remind-push")
        self.assertEqual(self.a.push.sent, ["あと8分で、10時から、会議です。"])
        self.assertEqual(len(self.s.said), n)
        self.idle[0] = 1
        self.assertIsNone(self.r.tick())           # 同じ予定は1回だけ

    def test_away_without_push_keeps_waiting(self):
        self.at(9, 52)
        self.idle[0] = 999
        self.assertIsNone(self.r.tick())
        self.idle[0] = 1
        self.assertEqual(self.r.tick(), "remind")  # 通知が無ければ、戻ってきたとき声で知らせる


class OneShotReminderTest(Base):
    def setUp(self):
        super().setUp()
        self.r.state.mark("2026-11-27", "morning")

    def test_parse_phrases(self):
        from ray import reminders
        now = dt.datetime(2026, 11, 27, 7, 0, tzinfo=JST)
        self.assertEqual(reminders.parse("15時にゴミを出すって知らせて", now), (now.replace(hour=15, minute=0), "ゴミを出す"))
        self.assertEqual(reminders.parse("30分後に洗濯物を取り込むってリマインドして", now), (now.replace(minute=30), "洗濯物を取り込む"))
        self.assertEqual(reminders.parse("明日の午後3時半に歯医者って教えて", now), (now.replace(day=28, hour=15, minute=30), "歯医者"))
        self.assertEqual(reminders.parse("6時に起きるって知らせて", now)[0], now.replace(day=28, hour=6, minute=0))  # 過ぎた時刻は明日
        self.assertIsNone(reminders.parse("今日の予定を教えて", now))
        self.assertIsNone(reminders.parse("15時にゴミを出す", now))

    def test_ask_stores_then_notifies_at_time_even_when_away(self):
        done = self.a.actions.run("15時にゴミを出すって知らせて")
        self.assertIn("15時に、「ゴミを出す」を知らせます。", done.text)

        class P:
            ready = True
            def __init__(self): self.sent = []
            def notify(self, title, body, url="/chat", tag=""):
                self.sent.append((title, body))
                return 1
        self.a.push = P()
        self.at(14, 59)
        self.assertIsNone(self.r.tick())
        self.at(15, 0)
        self.idle[0] = 999                         # 机にいない：通知だけ
        self.assertEqual(self.r.tick(), "reminder-push")
        self.assertEqual(self.a.push.sent, [("リマインダー", "リマインダーです。ゴミを出す")])
        self.idle[0] = 1
        self.assertIsNone(self.r.tick())           # 1回だけ

    def test_speaks_when_present_and_drops_very_old(self):
        self.a.actions.run("15時にゴミを出すって知らせて")
        self.at(15, 1)
        self.assertEqual(self.r.tick(), "reminder")
        self.assertEqual(self.s.said[-1], "リマインダーです。ゴミを出す")
        self.a.actions.run("16時に電話って知らせて")
        self.at(20, 0)                             # Mac が止まっていて、3時間以上過ぎた
        self.assertNotEqual(self.r.tick(), "reminder")


class TimerTest(Base):
    def test_parse_timer(self):
        from ray import reminders
        p = reminders.parse_timer
        self.assertEqual(p("3分タイマー"), {"op": "set", "seconds": 180, "label": ""})
        self.assertEqual(p("ラーメンのタイマー3分"), {"op": "set", "seconds": 180, "label": "ラーメン"})
        self.assertEqual(p("1時間30分のタイマーをセットして")["seconds"], 5400)
        self.assertEqual(p("30秒タイマーかけて")["seconds"], 30)
        self.assertEqual(p("5分測って")["seconds"], 300)
        self.assertEqual(p("タイマー止めて"), {"op": "cancel"})
        self.assertEqual(p("タイマーあと何分？"), {"op": "ask"})
        # 作りや見え方の話は、残りを聞かれたのではない（2026-12-08：「表示が見れない？」に残り時間を答えた）
        self.assertIsNone(p("タイマーの表示が見れない再起動できてないから？"))
        self.assertIsNone(p("先程のタイマーを表示するみたいな修正を加えたが見えないなぜ？"))
        self.assertIsNone(p("今日の予定を教えて"))
        self.assertEqual(reminders.say_dur(90), "1分30秒")

    def test_misheard_timer_and_restart(self):
        # 空耳の「タイム」もタイマーとして受ける。「止めて、スタート」は始め直す（2026-12-08）
        from ray import reminders
        p = reminders.parse_timer
        self.assertEqual(p("5分のタイムはけど")["seconds"], 300)
        self.assertEqual(p("10秒のタイムを設定")["seconds"], 10)
        self.assertIsNone(p("タイムラインを見せて"))
        self.assertEqual(p("5分ものタイマーストップ、スタート"), {"op": "restart", "seconds": 300, "label": ""})
        self.assertEqual(p("5分のタイマー止めて"), {"op": "cancel"})
        self.a.actions.run("5分タイマー")
        self.assertEqual(self.a.actions.run("5分のタイマーストップ、スタート").text, "タイマーを止めて、5分のタイマーを始めました。")
        self.assertEqual(len(self.r.rem.upcoming(self.t[0], "timer")), 1)
        self.a.actions.run("1分タイマー")
        self.assertEqual(self.a.actions.run("タイマー止めて").text, "タイマーを2つ止めました。")

    def test_clock_alarm_says_the_time(self):
        self.a.actions.run("6時半にアラームをかけて")
        self.t[0] = self.t[0].replace(hour=6, minute=30) + dt.timedelta(days=1)
        self.r.timer_tick(self.t[0])
        self.assertEqual(self.s.said[-1], "6時半です。アラームの時間です。")
        self.a.stop_alarm()

    def test_set_ask_cancel_and_ring_to_the_second(self):
        done = self.a.actions.run("3分タイマー")
        self.assertEqual(done.text, "3分のタイマーを始めました。")
        self.t[0] = self.t[0] + dt.timedelta(seconds=30)
        self.assertEqual(self.a.actions.run("タイマーあと何分？").text, "あと2分30秒です。")
        self.assertEqual(self.a.actions.run("タイマー止めて").text, "3分のタイマーを止めました。")  # 何を止めたかを言う
        self.assertEqual(self.a.actions.run("タイマー止めて").text, "動いているタイマーはありません。")

        self.a.actions.run("1分タイマー")
        t0 = self.t[0]
        self.t[0] = t0 + dt.timedelta(seconds=59)
        self.assertIsNone(self.r.timer_tick(self.t[0]))
        self.idle[0] = 999                          # 机にいなくても鳴る
        self.t[0] = t0 + dt.timedelta(seconds=60)
        self.assertEqual(self.r.timer_tick(self.t[0]), "timer")
        self.assertEqual(self.s.said[-1], "タイマーです。時間になりました。")
        self.assertIsNone(self.r.timer_tick(self.t[0]))   # 1回だけ

    def test_alarm_rings_until_stopped_and_can_be_off(self):
        # 鳴ったら、止めるまでアラームをくり返す。「アラームなしで」なら鳴らさない（2026-12-07）
        self.a.actions.run("1分タイマー")
        self.t[0] = self.t[0] + dt.timedelta(minutes=1)
        self.r.timer_tick(self.t[0])
        self.assertTrue(self.r.alarm.active)
        self.assertTrue(self.a.alarm_ringing())
        self.assertEqual(self.a.handle_text("止めて"), "アラームを止めました")
        self.assertFalse(self.r.alarm.active)
        self.assertEqual(self.a.actions.run("アラームなしで1分タイマー").text, "アラームなしで、1分のタイマーを始めました。")
        self.t[0] = self.t[0] + dt.timedelta(minutes=1)
        self.r.timer_tick(self.t[0])
        self.assertFalse(self.r.alarm.active)

    def test_screen_buttons_toggle_alarm_and_stop_one(self):
        self.a.actions.run("ラーメンのタイマー3分")
        self.a.actions.run("5分タイマー")
        self.r.timer_tick(self.t[0])
        view = self.a.hub.state["timers"]
        first = view[0]["id"]
        self.assertTrue(view[0]["alarm"])
        self.assertTrue(self.a.timer_command({"op": "alarm", "id": first, "on": False})["ok"])
        self.assertFalse(self.a.hub.state["timers"][0]["alarm"])
        self.assertTrue(self.a.timer_command({"op": "stop", "id": first})["ok"])
        self.assertEqual(len(self.a.hub.state["timers"]), 1)  # 1つだけ止まる
        self.a.actions.run("タイマー止めて")

    def test_pause_and_resume(self):
        # 一時停止の間は鳴らさず、再開したら続きから数える（2026-12-07）
        self.a.actions.run("1分タイマー")
        self.t[0] = self.t[0] + dt.timedelta(seconds=20)
        self.r.timer_tick(self.t[0])
        tid = self.a.hub.state["timers"][0]["id"]
        self.assertTrue(self.a.timer_command({"op": "pause", "id": tid})["ok"])
        view = self.a.hub.state["timers"][0]
        self.assertTrue(view["paused"])
        self.assertEqual(view["left"], 40000)
        self.t[0] = self.t[0] + dt.timedelta(minutes=5)
        self.assertIsNone(self.r.timer_tick(self.t[0]))  # 止めている間は鳴らない
        self.assertIn("一時停止中", self.a.actions.run("タイマーあと何分？").text)
        self.assertEqual(self.a.actions.run("タイマー再開").text, "タイマーを再開しました。")
        self.t[0] = self.t[0] + dt.timedelta(seconds=39)
        self.assertIsNone(self.r.timer_tick(self.t[0]))
        self.t[0] = self.t[0] + dt.timedelta(seconds=1)
        self.assertEqual(self.r.timer_tick(self.t[0]), "timer")  # 残りの40秒で鳴る
        self.a.stop_alarm()
        self.a.actions.run("3分タイマー")
        self.assertEqual(self.a.actions.run("タイマー一時停止").text, "タイマーを一時停止しました。")
        self.assertEqual(self.a.actions.run("タイマー止めて").text, "3分のタイマーを止めました。")  # 一時停止中も消せる

    def test_screen_gets_running_timers_only_on_change(self):
        sets = []
        orig = self.a.hub.set
        self.a.hub.set = lambda **kw: (sets.append(kw), orig(**kw))[1]
        self.assertIsNone(self.r.timer_tick(self.t[0]))
        self.assertEqual([k for k in sets if "timers" in k], [])        # 何も無ければ送らない（起動直後に空を送り続けない）
        self.a.actions.run("ラーメンのタイマー3分")
        self.r.timer_tick(self.t[0])
        view = [k["timers"] for k in sets if "timers" in k][-1]
        self.assertEqual([(t["label"], t["total"]) for t in view], [("ラーメン", 180)])
        self.assertEqual(view[0]["at"], int((self.t[0] + dt.timedelta(seconds=180)).timestamp() * 1000))
        n = len([k for k in sets if "timers" in k])
        self.r.timer_tick(self.t[0] + dt.timedelta(seconds=1))
        self.assertEqual(len([k for k in sets if "timers" in k]), n)    # 変わらなければ、もう送らない
        self.r.timer_tick(self.t[0] + dt.timedelta(seconds=180))        # 鳴ったら、一覧から消える
        self.assertEqual([k["timers"] for k in sets if "timers" in k][-1], [])
        self.a.actions.run("タイマー止めて")

    def test_ring_when_quiet_and_does_not_fire_reminders_early(self):
        self.r.state.set_quiet("2026-11-27", True)
        self.a.actions.run("ラーメンのタイマー1分")
        self.a.actions.run("15時にゴミを出すって知らせて")
        self.t[0] = self.t[0] + dt.timedelta(minutes=1)
        self.assertEqual(self.r.timer_tick(self.t[0]), "timer")
        self.assertEqual(self.s.said[-1], "タイマーです。ラーメンの時間です。")
        self.assertIsNone(self.r.tick())            # リマインダーはまだ（タイマーとは別に数える）


class EveningTest(Base):
    def setUp(self):
        super().setUp()
        self.r.state.mark("2026-11-27", "morning")
        self.at(22, 5)

    def test_asks_mood_and_records_answer(self):
        self.assertEqual(self.r.tick(), "evening")
        self.assertEqual(self.s.said[-1], routine.MOOD_Q)
        self.a.handle_text("4かな")
        self.assertIn("- 気分 4/5", self.daily.read_text(encoding="utf-8"))
        self.assertEqual(self.b.calls, [])

    def test_skips_when_mood_already_written(self):
        self.daily.write_text("## メモ\n- 気分 3/5\n", encoding="utf-8")
        self.assertIsNone(self.r.tick())

    def test_asks_again_once_when_not_answered(self):
        # 答えないまま別の話になったら、30分あとに一度だけ聞き直す（2026-12-08）
        self.assertEqual(self.r.tick(), "evening")
        self.at(22, 20)
        self.assertIsNone(self.r.tick())
        self.at(22, 36)
        self.assertEqual(self.r.tick(), "evening-again")
        self.assertEqual(self.s.said[-1], routine.MOOD_AGAIN_Q)
        self.at(23, 10)
        self.assertIsNone(self.r.tick())             # 聞き直すのは一度だけ

    def test_no_second_ask_after_answer(self):
        self.r.tick()
        self.a.handle_text("4かな")
        self.at(22, 40)
        self.assertIsNone(self.r.tick())

    def test_correction_right_after_replaces_the_line(self):
        """「4ね」が雑談に回り、間違えた5が残った（2026-12-30）"""
        self.r.tick()
        self.a.handle_text("5")
        self.a.handle_text("4ね")
        text = self.daily.read_text(encoding="utf-8")
        self.assertIn("- 気分 4/5", text)
        self.assertNotIn("- 気分 5/5", text)
        self.assertEqual(self.b.calls, [])

    def test_other_talk_after_mood_is_not_a_correction(self):
        for said in ("4時に起こして", "5かける4は", "ありがとう"):
            self.assertIsNone(routine.mood_fix(said), said)
        self.r.tick()
        self.a.handle_text("5")
        self.clock[0] += 100                         # 時間がたった「4」は、ふつうの話
        self.a.handle_text("4ね")
        self.assertIn("- 気分 5/5", self.daily.read_text(encoding="utf-8"))
        self.assertEqual(len(self.b.calls), 1)

    def test_answer_too_late_is_a_normal_question(self):
        self.r.tick()
        self.clock[0] += 1000
        self.a.handle_text("4")
        self.assertNotIn("気分", self.daily.read_text(encoding="utf-8"))


class QuietTest(Base):
    def test_quiet_today_then_back(self):
        self.a.handle_text("今日は静かにして")
        self.assertIn("声をかけません", self.s.said[-1])
        self.assertIsNone(self.r.tick())
        self.a.handle_text("声かけして")
        self.assertEqual(self.r.tick(), "morning")


class ParseTest(unittest.TestCase):
    def test_mood(self):
        for text, n in [("4", 4), ("４です", 4), ("三くらい", 3), ("よん", 4), ("5かな", 5), ("わからない", None), ("10", None),
                        # 2026-12-29・30 のログ：ものさしの5・言い直し・小数
                        ("今日の気分は5段階で4", 4), ("5段階で5", 5), ("五段階で三", 3), ("4/5", 4), ("5点満点中2", 2),
                        ("3かな?3点、2.5!2.5、今日", 3), ("3かな、いや4", 4), ("4。2時に寝る", 4), ("5段階", None)]:
            self.assertEqual(routine.parse_mood(text), n, text)

    def test_idle_seconds_reads_ioreg(self):
        class R:
            stdout = '  |   "HIDIdleTime" = 5000000000\n'
        with mock.patch("sys.platform", "darwin"):
            self.assertEqual(routine.idle_seconds(run=lambda *a, **k: R()), 5.0)


if __name__ == "__main__":
    unittest.main()
