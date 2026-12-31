"""テストから本物のウィキペディアへ聞きに行かない（つなぐ先のまねを渡したときだけ動かす）"""
from ray import facts as _facts

_lookup = _facts.lookup
_facts.lookup = lambda terms, urlopen=None: _lookup(terms, urlopen) if urlopen else ""

# テストの答えを、本物のとっておき（~/.ray/decks.json）に混ぜない。使うテストは置き場を渡す（test_replay.py）
from ray import config as _config

_config.DEFAULTS["present"].update(reuse_days=0, file="/nonexistent/decks.json")
