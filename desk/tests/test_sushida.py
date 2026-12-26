import threading
import unittest

from ray import sushida


class FakePage:
    """寿司打の代わり：画面の字は screens を順に、お題は words を順に出す"""

    def __init__(self, screens, words):
        self.screens, self.words, self.did = list(screens), list(words), []

    def click(self, x, y):
        self.did.append(("click", x, y))

    def press(self, key):
        self.did.append(("press", key))

    def run(self, body):
        return None

    def shot(self, x, y, w, h, typed="", wait=0):
        if (x, y, w, h) == sushida.WHOLE:
            return self.screens.pop(0) if self.screens else "結果"
        if typed:
            self.did.append(("type", typed))
        return self.words.pop(0) if self.words else None


def play(page, stop=None, y=253):
    return sushida.play(page, y, stop or threading.Event(), read=lambda b: b, read_all=lambda b: [b])


SCREENS = ["スタート遊び方", "難易度を決めた後、コースを選んでください", "スペースかEnterキーを押すとスタートします", "結果"]


class SushidaTest(unittest.TestCase):
    def test_wants(self):
        for q in ["寿司打をplayを押して実際にプレイして", "寿司打やって", "寿司打で遊んで", "寿司打の高級コースを打って"]:
            self.assertTrue(sushida.wants(q), q)
        for q in ["寿司打を開いて", "寿司打のコツを教えて", "寿司打って何？", "寿司を食べたい", "寿司打をやってみたい", "昨日寿司打で遊んだけど疲れた"]:
            self.assertFalse(sushida.wants(q), q)

    def test_course(self):
        self.assertEqual(sushida.course_of("寿司打をやって")[0], "5,000円")
        self.assertEqual(sushida.course_of("寿司打の高級コースをやって")[0], "10,000円")
        self.assertEqual(sushida.course_of("寿司打のお手軽をやって")[0], "3,000円")

    def test_romaji(self):
        self.assertEqual(sushida.romaji(["Ki-bo ー do"]), "ki-bo-do")
        self.assertEqual(sushida.romaji(["jankenpon！"]), "jankenpon!")
        self.assertEqual(sushida.romaji(["。、"]), "")

    def test_plays_to_the_end(self):
        page = FakePage(SCREENS, ["neko", "neko", "inu", "", "tori"])  # 同じお題が続けて写っても1語・読めない回は待つ
        p = play(page)
        self.assertEqual((p.words, p.keys, p.result), (3, 11, "結果"))
        self.assertEqual(page.did[:3], [("click", 250, 256), ("click", 259, 253), ("press", "Space")])
        self.assertEqual([d[1] for d in page.did[3:]], ["neko", "neko", "inu", "tori"])

    def test_waits_until_course_screen(self):
        page = FakePage(["", "スタート", "", *SCREENS[1:]], ["neko"])  # 画面が変わるまで、先のボタンを押さない
        self.assertEqual(play(page).words, 1)

    def test_screen_lost_after_typing_is_told(self):
        page = FakePage(SCREENS, ["neko"])
        shot = page.shot

        def lost(*a, **k):
            if k.get("typed"):
                raise OSError("canvas がない")
            return shot(*a, **k)
        page.shot = lost
        p = play(page)
        self.assertTrue(p.lost)
        self.assertIn("確かめられていません", sushida.answer(p, "5,000円"))

    def test_stop(self):
        stop = threading.Event()
        stop.set()
        page = FakePage(SCREENS, ["neko"])
        self.assertTrue(play(page, stop).stopped)
        self.assertEqual(page.did, [])

    def test_box(self):
        w, h = 200, 8
        row = bytes([120] * 30 + [255] * 3 + [30] * 134 + [255] * 3 + [120] * 30)
        self.assertEqual(sushida.box_of(row * h, w, h, w), (35, 164))
        self.assertIsNone(sushida.box_of(bytes([180]) * w * h, w, h, w))

    def test_route(self):
        from tests import test_codex as tc
        h, claude, cx, _ = tc.make(cmd=True)
        old = sushida.run
        self.addCleanup(setattr, sushida, "run", old)
        sushida.run = lambda cfg, text, stop: (sushida.Played(words=3, keys=11), "打ちました。")
        res = h.ask("寿司打をプレイして", lambda s: None)
        self.assertEqual((res.answer, res.by, cx.calls, claude.calls), ("打ちました。", "local", [], []))


if __name__ == "__main__":
    unittest.main()
