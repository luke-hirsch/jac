import logging

from llm_connector import complete
from llm_connector.base import LLM_GONE

logger = logging.getLogger(__name__)

# The most of a pasted sample the style distiller reads; the rebuild view refuses more.
MAX_SAMPLE_LEN = 6000


class PersonalityDistiller:
    """Turn what the user's anecdotes show into the personality dossier (1 LLM call).

    It reads the anecdotes' `shows` lines only, never their stories: the facts stay where they
    are, and the dossier comes out as traits, values and motives a writer can lean on without
    citing. Free prose out; any failure -> '' so the caller keeps the dossier it had.
    """

    _INSTRUCTION = (
        "Below are notes on what a candidate's own stories show about them: their values, how "
        "they work, what drives them. Write a compact personality description from them: 4 to 6 "
        "sentences, third person, plain and warm, the way a friend who knows their work would put "
        "it. It holds no facts: no names, places, employers, job titles, dates, numbers, events "
        "or stories, only traits, values, motivations and working style. Every sentence must make "
        "sense to a reader who has never heard the stories behind the notes: no hint at an event, "
        "no shorthand that needs explaining; say the trait plainly. Invent nothing beyond the "
        "notes. No headers, no markdown, no preamble."
    )

    def __init__(self, shows: list[str], *, executor):
        self.shows = [line.strip() for line in shows or [] if (line or "").strip()]
        self.executor = executor

    def distill(self) -> str:
        if not self.shows:
            return ""
        try:
            raw = complete(prompt=self._prompt(), executor=self.executor)
        except LLM_GONE:
            raise
        except Exception:
            logger.exception("PersonalityDistiller: LLM call failed")
            return ""
        return (raw or "").strip()

    def _prompt(self) -> str:
        notes = "\n".join(f"- {line}" for line in self.shows)
        return f"{self._INSTRUCTION}\n\nNOTES:\n{notes}\n\nDESCRIPTION:"


class StyleDistiller:
    """Turn a pasted writing sample into a compact, reusable WRITING-STYLE dossier (1 LLM call).

    Describes HOW the person writes — sentence rhythm, register, vocabulary, characteristic
    constructions — never WHAT the sample was about, so no facts can leak from here into a letter.
    Free prose out; any failure -> '' so the writer just falls back to no style hint.
    """

    _INSTRUCTION = (
        "Below is a sample of a person's own writing. Describe their WRITING STYLE so another writer "
        "could imitate their voice: sentence length and rhythm, register (formal↔casual), the kind "
        "of words they reach for and avoid, how they open and close, punctuation habits, how much "
        "they say about themselves. 3 to 6 sentences, written as instructions. Describe ONLY how "
        "they write: never the sample's topics or facts, and never quote it, not even a single "
        "phrase. Describe only what the sample shows; invent no habit it doesn't have. Write it "
        "in the sample's language. No headers, no markdown, no preamble."
    )

    def __init__(self, sample: str, *, executor):
        self.sample = sample or ""
        self.executor = executor

    def distill(self) -> str:
        if not self.sample.strip():
            return ""
        try:
            raw = complete(prompt=self._prompt(), executor=self.executor)
        except LLM_GONE:
            raise
        except Exception:
            logger.exception("StyleDistiller: LLM call failed")
            return ""
        return (raw or "").strip()

    def _prompt(self) -> str:
        return (
            f"{self._INSTRUCTION}\n\n"
            f"WRITING SAMPLE:\n{self.sample[:MAX_SAMPLE_LEN]}\n\nSTYLE:"
        )
