import asyncio

import pytest

from talkfront_agent.roman import romanize, romanize_stream

CASES = [
    ("जी बिल्कुल! अब से हम उर्दू में बात करेंगे।", "ji bilkul! ab se hum urdoo mein bat karenge."),
    ("क्या आप मुझे बता सकती हैं?", "kya aap mujhe bata sakti hain?"),
    ("Halochime की website पर", "Halochime ki website par"),
    ("करना ज़रूरी नहीं है", "karna zaroori nahi hai"),
    ("30 minutes free, بالکل", "30 minutes free, بالکل"),
    ("", ""),
]


@pytest.mark.parametrize(("raw", "want"), CASES)
def test_romanize(raw, want):
    assert romanize(raw) == want


@pytest.mark.parametrize(("raw", "want"), CASES)
def test_in_pieces_gives_the_same_text(raw, want):
    async def run(size):
        async def pieces():
            for i in range(0, len(raw), size):
                yield raw[i : i + size]

        return "".join([p async for p in romanize_stream(pieces())])

    for size in (1, 2, 5):
        assert asyncio.run(run(size)) == want
