"""テストから本物のウィキペディアへ聞きに行かない（つなぐ先のまねを渡したときだけ動かす）"""
from ray import facts as _facts

_lookup = _facts.lookup
_facts.lookup = lambda terms, urlopen=None: _lookup(terms, urlopen) if urlopen else ""
