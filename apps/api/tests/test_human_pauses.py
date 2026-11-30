from apps.api.channels.voice.human_pauses import humanize_clause, maybe_filler


def test_dash_becomes_comma():
    assert humanize_clause("Price hai 500 - bahut kam") == "Price hai 500, bahut kam"


def test_leading_marker_gets_comma():
    assert humanize_clause("haan main bata deta hoon").startswith("haan, main")


def test_long_clause_gets_one_breath():
    out = humanize_clause("Aap kal subah dus baje aa jaiye aur hum aapko poori demo dikha denge")
    assert out.count(",") == 1 and ", aur" in out


def test_numbers_untouched():
    assert "1,50,000" in humanize_clause("Kimat 1,50,000 rupaye hai")


def test_filler_deterministic_and_skips_questions_and_short():
    s = "Main aapko poori details abhi bata deta hoon"
    assert maybe_filler(s) == maybe_filler(s)
    assert maybe_filler("Kya aap kal free hain, bataiye zara?") == "Kya aap kal free hain, bataiye zara?"
    assert maybe_filler("Theek hai") == "Theek hai"
    hits = [maybe_filler(f"Main aapko detail number {i} abhi batata hoon") for i in range(30)]
    assert 0 < sum(h.startswith(("hmm,", "acha,", "haan,")) for h in hits) < 30
