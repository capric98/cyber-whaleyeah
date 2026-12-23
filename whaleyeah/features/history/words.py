"""Divides texts and queries into the words by which messages are found."""

import asyncio

import jieba


async def split(text: str) -> list[str]:
    """Return the words of a text. Those that jieba finds within another word count too."""
    return await asyncio.to_thread(jieba.lcut_for_search, text)


def trim_tokens(tokens: list[str]) -> list[str]:
    """Leave out repeated words, space and single characters such as punctuation marks."""
    results = []
    tmemory = set()

    for v in tokens:
        v = v.strip()
        if len(v.encode())<=1 and (not v.isalpha()): continue
        if v not in tmemory:
            tmemory.add(v)
            results.append(v)

    return results
