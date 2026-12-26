import unittest

from ray import brain, pcops
from tests.test_ray import cfg


class PcOpsTest(unittest.TestCase):
    def test_wanted(self):
        self.assertEqual(pcops.wanted(cfg(), "VS Code で Ray を開いて"), {"vscode"})
        self.assertEqual(pcops.wanted(cfg(), "ブラウザでフォームに入力して"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "今日の予定は？"), set())
        self.assertEqual(pcops.wanted(cfg(), "ブラウザーを開いて株式会社斜め上のページを出して"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "Anthropic のサイトを開いて"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "次のページを読んで"), set())
        self.assertEqual(pcops.wanted(cfg(), "VSコード開いて\n（今の質問）\nこんにちは"), set())

    def test_tools_only_when_wanted(self):
        self.assertNotIn("--mcp-config", brain.build_command(cfg()))
        cmd = brain.build_command(cfg(), ops={"browser"})
        self.assertIn("--mcp-config", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("mcp__playwright__browser_click", cmd)
        self.assertIn("mcp__playwright__browser_mouse_click_xy", cmd)  # 絵の中のボタン
        self.assertNotIn("mcp__playwright__browser_mouse_drag_xy", cmd)
        deny = cmd[cmd.index("--disallowedTools"):]
        self.assertIn("mcp__playwright__browser_run_code_unsafe", deny)


class CodexBrowserTest(unittest.TestCase):
    """ブラウザの頼みは、まず Codex（Cmd）に同じ道具を載せて試す（2026-12-15）"""

    def test_codex_args_limit_tools_and_preapprove(self):
        from ray import codex
        c = cfg()
        cmd = codex.build_command(c, ops={"browser"})
        flags = " ".join(cmd)
        self.assertIn('mcp_servers.playwright.command="npx"', flags)
        self.assertIn("--cdp-endpoint", flags)
        # 写真・記録は Cmd（作業フォルダ）の外に置く。置き場がないと Cmd に .playwright-mcp/ ができてコミットされていた
        self.assertIn("--output-dir", flags)
        out = pcops.output_args(c)[-1]
        self.assertTrue(out.endswith("/.ray/playwright") and not out.startswith("~"), out)
        self.assertIn('default_tools_approval_mode="approve"', flags)
        tools = next(x for x in cmd if x.startswith("mcp_servers.playwright.enabled_tools="))
        self.assertIn("browser_navigate", tools)
        self.assertNotIn("browser_evaluate", tools)
        self.assertNotIn("run_code_unsafe", tools)
        self.assertNotIn("file_upload", tools)
        self.assertEqual(cmd[-1], "-")
        self.assertNotIn("mcp_servers", " ".join(codex.build_command(c)))
        prompt, _ = pcops.codex_args(c, {"browser"})
        self.assertIn("パスワード", prompt)
        self.assertIn("「確認です。」で始めない", prompt)
        self.assertIn("再生中", prompt)

    def test_off_switch(self):
        c = cfg()
        self.assertTrue(pcops.codex_wanted(c, {"browser"}))
        self.assertFalse(pcops.codex_wanted(c, {"vscode"}))
        c["browser"]["codex"] = False
        self.assertFalse(pcops.codex_wanted(c, {"browser"}))


class CodexBrowserRouteTest(unittest.TestCase):
    def make(self, fail=False):
        from tests import test_codex as tc

        class OpsCodex(tc.FakeCodex):
            def ask(self, text, on_text, history=None, where="self", data="", files=None, ops=None):
                res = super().ask(text, on_text, history=history, where=where, data=data, files=files)
                self.calls[-1]["ops"] = ops
                if not fail:
                    res.answer = "株式会社斜め上のページを開きました。送信してよいですか？"
                return res
        h, claude, cx, _ = tc.make(cx=OpsCodex(fail=fail), cmd=True)
        self.started = []
        orig = pcops.start_browser
        pcops.start_browser = lambda cfg, **k: self.started.append(1)
        self.addCleanup(setattr, pcops, "start_browser", orig)
        return h, claude, cx

    def test_browser_goes_to_codex_with_tools_and_yes_continues(self):
        h, claude, cx = self.make()
        res = h.ask("ブラウザーを開いて株式会社斜め上のページを出して", lambda s: None)
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual(cx.calls[0]["ops"], {"browser"})
        self.assertEqual(claude.calls, [])
        self.assertTrue(self.started)
        h.ask("はい", lambda s: None, session_id=h.conv)
        self.assertEqual(cx.calls[1]["ops"], {"browser"})
        self.assertEqual(claude.calls, [])

    def test_falls_back_to_claude(self):
        h, claude, cx = self.make(fail=True)
        h.ask("ブラウザーを開いて株式会社斜め上のページを出して", lambda s: None)
        self.assertEqual(len(cx.calls), 1)
        self.assertEqual(len(claude.calls), 1)


class ExtensionModeTest(unittest.TestCase):
    """ふだんの Chrome（ログインしたまま）を拡張機能でつなぐ（[browser] mode = "extension"）"""

    def cfg(self, **kw):
        c = cfg()
        c["browser"].update(mode="extension", **kw)
        return c

    def test_default_is_ray_chrome(self):
        args = pcops.mcp_args(cfg())
        self.assertIn("--cdp-endpoint", args)
        self.assertNotIn("--extension", args)
        # 写真・記録は Cmd（作業フォルダ）の外に置く。置き場がないと Cmd に .playwright-mcp/ ができてコミットされていた
        out = args[args.index("--output-dir") + 1]
        self.assertTrue(out.endswith("/.ray/playwright") and not out.startswith("~"), out)

    def test_extension_args_and_prompt(self):
        import os
        c = self.cfg(blocked_origins=["https://example-bank.jp"], extension_token="tok")
        self.addCleanup(os.environ.pop, pcops.TOKEN_ENV, None)
        args = pcops.mcp_args(c)
        self.assertIn("--extension", args)
        self.assertNotIn("--cdp-endpoint", args)
        self.assertNotIn("tok", " ".join(args))  # 合鍵は引数に出さない
        self.assertEqual(os.environ[pcops.TOKEN_ENV], "tok")
        blocked = args[args.index("--blocked-origins") + 1]
        self.assertIn("https://mail.google.com", blocked)
        self.assertIn("https://example-bank.jp", blocked)
        self.assertIn("--output-dir", args)
        prompt, flags = pcops.codex_args(c, {"browser"})
        self.assertIn("ふだんの Chrome", prompt)
        self.assertIn(f'mcp_servers.playwright.env_vars=["{pcops.TOKEN_ENV}", "{pcops.EXEC_ENV}"]', flags)
        p, _, _, extra = pcops.command_args(c, {"browser"})
        self.assertIn("ふだんの Chrome", p)
        self.assertIn("--extension", extra[extra.index("--mcp-config") + 1])

    def test_no_ray_chrome_started(self):
        started = []
        pcops.start_browser(self.cfg(), popen=lambda *a, **k: started.append(a),
                            opener=lambda *a, **k: (_ for _ in ()).throw(OSError()))
        self.assertEqual(started, [])
