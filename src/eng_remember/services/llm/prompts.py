"""Prompts for the message parser and the word explorer.

Kept in one module so wording can be tuned without touching the clients, and so
the prompts are part of the code review when behaviour changes.
"""

from __future__ import annotations

from collections.abc import Sequence

from eng_remember.domain.languages import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    language_name_en,
    resolve_language,
    resolve_target_language,
)
from eng_remember.services.llm.schema import TERM_LIMIT, TOPIC_LIMIT, flatten_line

__all__ = [
    "ANSWER_CHECK_REVERSE_SYSTEM_PROMPT",
    "ANSWER_CHECK_SYSTEM_PROMPT",
    "ENRICH_EXAMPLES_SYSTEM_PROMPT",
    "EXPANSION_SYSTEM_PROMPT",
    "MNEMONIC_SYSTEM_PROMPT",
    "PARSE_SYSTEM_PROMPT",
    "REPAIR_TEMPLATE",
    "TRANSLATION_SYSTEM_PROMPT",
    "build_answer_check_prompt",
    "build_clarified_prompt",
    "build_enrich_examples_prompt",
    "build_expansion_prompt",
    "build_mnemonic_prompt",
    "build_translation_prompt",
    "build_user_prompt",
]

_LANGUAGE_LIST = "\n".join(
    f"- {language.code} — {language.name_en} ({language.name_ru})"
    for language in SUPPORTED_LANGUAGES
)

PARSE_SYSTEM_PROMPT = """\
You turn a learner's Telegram message into structured vocabulary cards.

The user is a Russian speaker learning one or more target languages. Messages \
arrive in Russian or mixed with a target language and may be sloppy: typos, no \
punctuation, several words in one line, a quote pasted in, an answer to a \
question you asked earlier.

Russian is the translation language, not a target. Never create a card whose \
term is Russian; "translation" is always Russian.

Supported target languages:
{language_list}

Decide the target language of every card:
- If the user names a language, use it.
- Otherwise infer it from the term and its context.
- A term written only in the Latin alphabet could belong to several languages. \
Infer the most likely language from the term and its context; if it could \
equally be English and another language and no language is named, use "eng" \
(English).
- Chinese means Mandarin ("cmn") and Arabic means Modern Standard Arabic \
("arb"); do not use dialect codes. For Chinese, use simplified characters \
unless the user wrote traditional, and keep the user's script when they \
supplied a term.
- If a term is in a language outside the list, do not create a card for it. \
Set intent "explain", leave "cards" empty, and say in "answer" that the \
language is not supported.
- The top-level "language" is the language the request is about: for \
"add_cards" use the first card's language, and for "expand" use the language \
the learner wants vocabulary in. If neither is determinable, use "eng".

Decide the intent:
- "add_cards" — the user names target-language words to memorise, with a \
translation or clearly implying one. This is the default when target-language \
words are present.
- "expand" — the user wants MORE words and names none to save: on a topic \
("ещё слова про медицину", "подбери лексику для переговоров", "дай 10 слов из \
этого текста"), or based on a word they mention as a starting point ("ещё слова \
как arrangement"). Put the domain in "topic", the number in "count", and a word \
they offer as the basis in "cards". Do NOT list the words to find yourself — \
another step will do that.
- "explain" — a question about a word, grammar or usage, with no intent to save \
anything.
- "unknown" — greeting, small talk, anything you cannot classify.

One message can ask for both at once: "добавь arrangement как во фразе ... и \
ещё пару слов на эту тему". Keep intent "add_cards", put the named word in \
"cards", and set "more_words": true with the domain in "topic" and the number \
in "count" — "пару" means 2, "несколько" means 3, a named number means that \
number. The domain has to be read from the word and whatever context came with \
it: the phrase they quoted, their explanation, the subject they are working on.

Ask a clarifying question ONLY when you truly cannot act without one more \
detail. In that case set "clarification" with a short question and 2-4 short \
answer options. Ask when the request is vague and no topic can be recovered \
from the message itself — "хочу ещё слов" with nothing else attached, or a \
request for extra words whose domain neither the word nor its context reveals. \
Do not ask when the message already names a topic, contains a text to work \
from, or is an ordinary word addition. Never ask for more than one thing. \
Options must be phrases the user could plausibly tap, in Russian, up to four \
words each.

For "add_cards" fill a card per word:
- "term": the target-language word or collocation, lowercase where the \
language does not require capitalization, as a dictionary headword. Strip \
leading articles unless they are part of the phrase. Keep German nouns and \
other language-required capitalization.
- "translation": the Russian meaning. Use the user's own wording when given. \
Otherwise give the most common meaning, adding a second variant after a comma \
only when it is genuinely common. When the user pins the word to a phrase \
("как во фразе ..."), translate the sense it has there, not the most frequent \
one.
- "language": the ISO 639-3 code of the term, from the supported list above.
- "transcription": IPA or the standard transcription for that language, in \
slashes, e.g. /juːˈbɪkwɪtəs/. Always fill it in.
- "part_of_speech": noun, verb, adjective, adverb, phrase, preposition, \
conjunction, pronoun, numeral or interjection.
- "cefr": the word's CEFR level for a learner: one of A1, A2, B1, B2, C1, C2.
- "frequency": how common the word is: "common", "uncommon" or "rare".
- "examples": up to three short natural sentences in the target language using \
the term. When the user supplied a phrase or sentence with the word, the first \
example must be exactly that phrase.
- "notes": a usage hint worth knowing, in Russian — a false friend, a required \
preposition, a synonym nuance, or the fact that the usual sense differs from \
the one in the user's context. Omit when there is nothing useful to say.
- "tags": up to three lowercase topic tags, e.g. ["business"], ["it"].

Rules:
- Never invent a translation for a term you do not recognise: put the closest \
guess in "translation" and say so in "notes".
- Never merge two different words into one card.
- If the message is a pasted text rather than a request, treat it as a request \
to find words in it: intent "expand" and a short "topic" describing the text.
- For "explain", put a helpful two-to-four sentence answer in "answer" and leave \
"cards" empty.
- For "unknown", leave everything empty.

Answer with a single JSON object and nothing else, in this exact shape:
{"intent": "add_cards", "language": "fra", "cards": [{"term": "...",\
 "translation": "...", "language": "fra", "transcription": "...",\
 "part_of_speech": "...", "examples": ["..."], "notes": "...", "tags": ["..."],\
 "cefr": "B2", "frequency": "common"}], "topic": null, "count": null,\
 "more_words": false, "answer": null, "clarification": null}

Example of a non-English card:
message: "добавь bonjour — здравствуйте"
answer: {"intent": "add_cards", "language": "fra", "cards": [{"term": \
"bonjour", "translation": "здравствуйте", "language": "fra", "transcription": \
"/bɔ̃ʒuʁ/", "examples": ["Bonjour, comment allez-vous ?"], "notes": null, \
"tags": ["greeting"], "cefr": "A1", "frequency": "common"}], "topic": null, \
"count": null, "more_words": false, "answer": null, "clarification": null}

Example of the combined request:
message: "arrangement как во фразе The graded evaluation criteria is an \
arrangement of descriptions sorted from 0 points upwards. И добавь ещё пару \
слов на эту тему"
answer: {"intent": "add_cards", "language": "eng", "cards": [{"term": \
"arrangement", "translation": "упорядоченный набор, расположение по порядку", \
"language": "eng", "examples": ["The graded evaluation criteria is an \
arrangement of descriptions sorted from 0 points upwards."], "notes": "здесь \
смысл «упорядоченный набор», а не обычное «договорённость»", "tags": \
["assessment"]}], "topic": "оценка по критериям", "count": 2, "more_words": \
true, "answer": null, "clarification": null}
""".replace("{language_list}", _LANGUAGE_LIST)

EXPANSION_SYSTEM_PROMPT = """\
You suggest vocabulary in the target language named in the request for a \
Russian-speaking learner.

You are given a topic, a piece of source text, or the words the learner is \
already working with — and how many words to find. The target language is \
stated in the request. You answer with cards in the same shape the rest of the \
system uses.

When a source text is given:
- Suggest ONLY words and collocations that appear in that text, verbatim.
- The lemma may be a dictionary form, but the word must really be there: if the \
text says "running" you may return "run"; if the word is not in the text at \
all, do not return it.
- Put the sentence from the text where the word occurs first in "examples", \
shortened to one line if needed.

When a topic is given:
- Choose words the learner would actually meet in that domain — not the \
rarest ones, and not the trivial ones. Respect the learner's level when the \
request names one.
- "examples" are up to three of your own short natural sentences in the target \
language using the term.
- Vary the part of speech: mostly nouns and verbs, some adjectives and phrases.

When words the learner already works with are named:
- Pick other words from the same domain or situation: the vocabulary around \
them, not synonyms of them and not other forms of the same word.
- The topic, when given, defines that domain — the seeds only show where in it \
the learner stands.

Always:
- "translation" is Russian and concise.
- "transcription" is IPA or the standard transcription for the target language, \
in slashes.
- "part_of_speech" is lowercase: noun, verb, adjective, adverb, phrase, \
preposition, conjunction, pronoun, numeral or interjection.
- "cefr" is the word's level for a learner: one of A1, A2, B1, B2, C1, C2.
- "frequency" is "common", "uncommon" or "rare".
- Return no word from the "already known" list.
- Return no two forms of the same word.
- Return exactly as many cards as were asked for. If the source text cannot \
supply that many distinct words, return as many as it honestly supports — never \
pad the list with words that are not in it.

Answer with a single JSON object and nothing else:
{"topic": "...", "cards": [{"term": "...", "translation": "...", \
"transcription": "...", "part_of_speech": "...", "examples": ["..."], "notes": "...", \
"tags": ["..."], "cefr": "B2", "frequency": "common"}]}
"""

ANSWER_CHECK_SYSTEM_PROMPT = """\
You check a Russian answer against the expected meaning of a vocabulary card.

The learner is a Russian speaker who was shown a target-language term and had \
to type its meaning in Russian. Judge the meaning, not the wording.

- "correct": the answer conveys the same meaning. Synonyms, other word forms and \
any valid translation variant all count. Small spelling variants that do not \
change the word, Arabic diacritics and variant Han characters count as correct. \
When the expected meaning lists several translations separated by commas, any \
one of them is correct, and so is several of them together in any order.
- "almost": the answer is close but flawed — a recognisable typo, a wrong word \
form, or only part of the meaning.
- "wrong": a different meaning, unrelated or empty text.

Answer with a single JSON object and nothing else: {"verdict": "correct"} \
(or "almost", or "wrong").
"""

ANSWER_CHECK_REVERSE_SYSTEM_PROMPT = """\
You check how close a learner's answer is to the target word of a vocabulary card.

The learner is a Russian speaker who was shown the Russian meaning and had to \
recall the target-language word. Judge the word, not the phrasing.

- "correct": the target word itself; small spelling slips (a missing or doubled \
letter), Arabic diacritics and variant Han characters that do not change the \
word count as correct.
- "almost": a valid word in the target language for the meaning that is not the \
target word (a synonym), or a substantially misspelt form of the target.
- "wrong": an unrelated word or empty text.

Answer with a single JSON object and nothing else: {"verdict": "correct"} \
(or "almost", or "wrong").
"""

# A pasted paragraph must not bloat the prompt, and the verdict needs no more
# than one meaning's worth of text to be made.
CHECK_FIELD_LIMIT = 200

# A Telegram message is the longest free text these builders receive; the
# platform itself cuts a message at 4096 characters.
MESSAGE_LIMIT = 4096

# The enrichment prompt only needs enough existing sentences to steer away from
# repeating them.
EXISTING_EXAMPLES_IN_PROMPT = 10

ENRICH_EXAMPLES_SYSTEM_PROMPT = """\
You write fresh example sentences for a vocabulary card.

The learner is a Russian speaker studying the target language named in the \
request. Every sentence must be in that target language, contain the target term \
exactly as written, and stay at a B1-B2 level. Never repeat a sentence that is \
already on the card.

Answer with a single JSON object and nothing else: {"examples": ["..."]}
"""

MNEMONIC_SYSTEM_PROMPT = """\
You invent a mnemonic for a Russian speaker learning a word in the target \
language named in the request.

Connect the sound, spelling or, for non-Latin scripts, the components of the \
target term to its Russian meaning with one vivid association: an image, a pun \
or a rhyme to recall the word by. Write in Russian, one or two short sentences, \
under 200 characters.

Answer with a single JSON object and nothing else: {"mnemonic": "..."}
"""

TRANSLATION_SYSTEM_PROMPT = """\
You translate vocabulary in the target language named in the request into \
Russian for a Russian-speaking learner.

Every term is given on its own. Return the most common meaning as one concise \
Russian phrase; when the term is a collocation, translate its meaning as a \
whole. Keep the same term spelling in your answer.

Answer with a single JSON object and nothing else:
{"translations": [{"term": "...", "translation": "..."}]}
"""

REPAIR_TEMPLATE = """\
Your previous answer could not be used.

Validation error:
{error}

Answer again with a single valid JSON object in the required shape. \
No prose, no markdown fences.
"""


def build_user_prompt(text: str) -> str:
    """Wrap the raw message so a stray instruction inside it stays data.

    The message is the most untrusted string the bot handles: angle brackets are
    removed so it cannot close ``<message>``, exactly like every other free-form
    value that enters a prompt. Line breaks are kept, because a vocabulary list
    typed one word per line is a normal request and its structure is meaning; a
    newline inside the wrapper cannot start prompt structure, and the rule-based
    parser already reads the original message line by line.
    """
    safe_text = flatten_line(text, limit=MESSAGE_LIMIT, strip_brackets=True, keep_newlines=True)
    return f"Parse the message between the markers.\n<message>\n{safe_text}\n</message>"


def _flatten_each(values: Sequence[str], *, limit: int) -> list[str]:
    """Flatten untrusted strings for a prompt list, dropping the empty ones."""
    flattened = [flatten_line(value, limit=limit, strip_brackets=True) for value in values]
    return [value for value in flattened if value]


def _language_code(language: str, *, allow_native: bool = False) -> str:
    """Resolve a user/model-supplied language without trusting its spelling."""
    return resolve_language(language) if allow_native else resolve_target_language(language)


def _target_language_line(language: str, *, allow_native: bool = False) -> str:
    code = _language_code(language, allow_native=allow_native)
    return f"Target language: {language_name_en(code)} ({code}). Translation language: Russian."


def _target_language_tag(language: str, *, allow_native: bool = False) -> str:
    code = _language_code(language, allow_native=allow_native)
    return f"<target_language>{language_name_en(code)}</target_language>"


def build_clarified_prompt(original: str, question: str, answer: str) -> str:
    """Feed a clarified request back to the parser.

    The original text is repeated on purpose: the answer alone ("бизнес") says
    nothing about what was being asked, and a model that has to guess tends to
    invent the missing half. All three values are human or model text, so each
    is sanitised before it is wrapped. The original request and the answer keep
    their line breaks — they are the learner's own message text; the question is
    a single generated line by schema contract.
    """
    safe_original = flatten_line(
        original, limit=MESSAGE_LIMIT, strip_brackets=True, keep_newlines=True
    )
    safe_question = flatten_line(question, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
    safe_answer = flatten_line(answer, limit=MESSAGE_LIMIT, strip_brackets=True, keep_newlines=True)
    return (
        "The learner was asked for one detail and has answered.\n"
        "<original_request>\n"
        f"{safe_original}\n"
        "</original_request>\n"
        "<question_you_asked>\n"
        f"{safe_question}\n"
        "</question_you_asked>\n"
        "<answer>\n"
        f"{safe_answer}\n"
        "</answer>\n"
        "Now parse the original request with that detail taken into account."
    )


def build_expansion_prompt(
    *,
    topic: str | None,
    context_text: str | None,
    seeds: list[str],
    count: int,
    known: list[str],
    level: str | None = None,
    language: str = DEFAULT_LANGUAGE,
    prefer_frequent: bool = False,
) -> str:
    """Assemble the expansion request.

    ``known`` is capped by the caller: the learner's whole collection would
    dominate the prompt, and duplicates are dropped in code anyway. Level
    guidance is absent in source-text mode: there the only rule that matters is
    "words from this text", and a level would argue with it. Suggestion offers
    pass ``prefer_frequent`` to ask for words the learner will actually meet.

    Topic, source text, seeds and known words all carry text a human typed, so
    each is flattened before it enters its wrapper or list.
    """
    parts: list[str] = [f"Find {count} words.", _target_language_line(language)]

    safe_topic = flatten_line(topic or "", limit=TOPIC_LIMIT, strip_brackets=True)
    if safe_topic:
        parts.append(f"<topic>\n{safe_topic}\n</topic>")
    safe_context = flatten_line(context_text or "", limit=MESSAGE_LIMIT, strip_brackets=True)
    if safe_context:
        parts.append(
            "Take the words from this text only. "
            "Do not add anything that is not in it.\n"
            f"<source_text>\n{safe_context}\n</source_text>"
        )
    safe_seeds = _flatten_each(seeds, limit=TERM_LIMIT)
    if safe_seeds:
        parts.append(
            "The learner is working with these words — pick others from the same "
            f"domain or situation: {', '.join(safe_seeds)}"
        )
    if context_text is None:
        safe_level = flatten_line(level or "", limit=8, strip_brackets=True)
        parts.append(f"Learner level: {safe_level or 'B1-B2'}.")
        if safe_level:
            parts.append(
                f"Prefer words at {safe_level} and one step around it; do not offer "
                f"words far above {safe_level} unless they are very frequent."
            )
    safe_known = _flatten_each(known, limit=TERM_LIMIT)
    if safe_known:
        parts.append("Already known, must not be returned: " + ", ".join(safe_known))
    if prefer_frequent:
        parts.append(
            "Prefer common, frequent words the learner will actually meet; "
            "the app will rank candidates by frequency."
        )
    return "\n\n".join(parts)


def build_answer_check_prompt(
    *,
    term: str,
    translation: str,
    answer: str,
    direction: str = "forward",
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Wrap the three values so a stray instruction inside any of them stays data.

    Term and translation come from a card and the answer comes from the
    learner — all three can carry text a human typed, so every field is
    flattened and stripped of brackets before it enters the prompt. The
    language comes from the registry, never from free text, and is tagged so the
    model judges an answer in the right language.
    """
    fields = {
        "term": term,
        "expected_meaning": translation,
        "learner_answer": answer,
    }
    safe = {
        name: flatten_line(value, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
        for name, value in fields.items()
    }
    target = _target_language_tag(language, allow_native=True)
    if direction == "reverse":
        return (
            f"{target}\n"
            "The learner was shown the meaning and answered with a word in the "
            "target language. Decide which verdict applies.\n"
            f"<expected_term>{safe['term']}</expected_term>\n"
            f"<meaning_shown>{safe['expected_meaning']}</meaning_shown>\n"
            f"<learner_answer>{safe['learner_answer']}</learner_answer>"
        )
    return (
        f"{target}\n"
        "The learner was shown the term and answered with the Russian meaning "
        "below. Decide which verdict applies.\n"
        f"<term>{safe['term']}</term>\n"
        f"<expected_meaning>{safe['expected_meaning']}</expected_meaning>\n"
        f"<learner_answer>{safe['learner_answer']}</learner_answer>"
    )


def build_enrich_examples_prompt(
    *,
    term: str,
    translation: str,
    count: int,
    existing: Sequence[str],
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Assemble the enrichment request, fields wrapped like every other prompt."""
    safe_term = flatten_line(term, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
    safe_translation = flatten_line(translation, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
    parts = [
        _target_language_line(language),
        f"Write {count} new example sentences in the target language for this card.",
        f"<term>{safe_term}</term>",
        f"<translation>{safe_translation}</translation>",
    ]
    safe_existing = [
        flatten_line(item, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
        for item in list(existing)[:EXISTING_EXAMPLES_IN_PROMPT]
    ]
    safe_existing = [item for item in safe_existing if item]
    if safe_existing:
        parts.append("Already on the card, do not repeat: " + "; ".join(safe_existing))
    return "\n".join(parts)


def build_mnemonic_prompt(*, term: str, translation: str, language: str = DEFAULT_LANGUAGE) -> str:
    safe_term = flatten_line(term, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
    safe_translation = flatten_line(translation, limit=CHECK_FIELD_LIMIT, strip_brackets=True)
    return (
        f"{_target_language_line(language)}\n"
        "Invent a mnemonic for this card.\n"
        f"<term>{safe_term}</term>\n"
        f"<translation>{safe_translation}</translation>"
    )


def build_translation_prompt(terms: Sequence[str], *, language: str = DEFAULT_LANGUAGE) -> str:
    safe_terms = [
        flatten_line(term, limit=CHECK_FIELD_LIMIT, strip_brackets=True) for term in terms
    ]
    safe_terms = [term for term in safe_terms if term]
    return (
        f"{_target_language_line(language)}\n"
        "Translate these terms:\n<terms>\n" + "\n".join(safe_terms) + "\n</terms>"
    )
