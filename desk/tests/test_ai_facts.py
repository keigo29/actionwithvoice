import unittest

from ray import local


class AiFactsTest(unittest.TestCase):
    def test_ai_product_questions_are_searched(self):
        for text in ("claude duet って何？", "museに似てるの？", "claude duetとミューズって似てるの？",
                     "ミューズってFacebookのaiだよね"):
            self.assertTrue(local.needs_search(text), text)

    def test_small_talk_is_not_searched(self):
        for text in ("こんにちは", "ありがとう", "カレーの作り方を教えて"):
            self.assertFalse(local.needs_search(text), text)
