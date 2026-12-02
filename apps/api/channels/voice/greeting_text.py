"""What a call's opening says: validation, the org's brand, and the line derived from a script.

Shared by both voice engines, so it must not import either engine or any speech code.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict
from typing import Any

import structlog

from apps.api.config import settings

logger = structlog.get_logger(__name__)

MAX_GREETING_CHARS = 300

# What counts as telling the caller it is an AI. "AI" is matched case-
# sensitively on purpose: case-insensitively it would also hit Hinglish words.
_DISCLOSURE_RE = re.compile(
    r"\bAI\b|\bA\.I\.|(?i:artificial|virtual assistant|digital assistant|automated|\bbot\b)"
    r"|एआई|ए\s?आई|ए\.आई|बॉट|वर्चुअल|कृत्रिम"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class GreetingError(ValueError):
    """The submitted greeting text can't be used."""


def has_ai_disclosure(text: str) -> bool:
    return bool(_DISCLOSURE_RE.search(text))


def validate_greeting(text: str | None, *, require_disclosure: bool | None = None) -> str | None:
    """Normalise and validate an org greeting. ``None``/blank clears it.

    Raises ``GreetingError`` (a ``ValueError``) with a message safe to show.
    """
    if text is None:
        return None
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    if _CONTROL_RE.search(text):
        raise GreetingError("Greeting contains unsupported control characters.")
    if len(cleaned) > MAX_GREETING_CHARS:
        raise GreetingError(f"Greeting is too long ({len(cleaned)} > {MAX_GREETING_CHARS} characters).")
    needs = settings.voice_greeting_ai_disclosure if require_disclosure is None else require_disclosure
    if needs and not has_ai_disclosure(cleaned):
        raise GreetingError(
            "Greeting must tell the caller they are speaking to an AI assistant "
            '(for example "...main <company> ka AI assistant hoon...").'
        )
    return cleaned


def default_greeting_example(brand: str, ai_disclosure: bool) -> str:
    if ai_disclosure:
        return f"Namaste, main {brand} ka AI assistant Veer bol raha hoon. Main aapki kya madad kar sakta hoon?"
    return f"Namaste, {brand} se Veer bol raha hoon. Main aapki kya madad kar sakta hoon?"


def effective_brand(org: Any) -> str:
    """The brand spoken on this org's calls: its own ``voice_brand`` if set, else the legacy platform
    brand. Orgs that existed before ``Org.voice_brand`` have NULL, so they keep the brand they always
    had; new orgs are created with ``settings.voice_new_org_brand``."""
    own = getattr(org, "voice_brand", None) if org is not None else None
    return own or settings.voice_brand_name


def greeting_instruction(
    org_greeting: str | None,
    brand: str,
    ai_disclosure: bool,
    notice: str | None = None,
    from_script: bool = False,
) -> str:
    """The ``response.create`` instruction that opens the call. ``notice`` is the org's spoken
    recording notice (policy mode "notice"), said once right after the greeting. ``from_script``: the call
    runs on a custom script, so with no fixed org greeting the opening is taken from that script (its own
    first line, name and persona) instead of the generic example, which names a different agent."""
    if org_greeting:
        spoken = (
            "Begin the call now by saying exactly this greeting, word for word, in a "
            f"natural voice: {org_greeting!r}."
        )
        if notice:
            return (
                f"{spoken} Then, straight after it, say exactly this notice: {notice!r}. Say nothing else "
                "and add nothing before or after, then stop and wait for the caller."
            )
        return spoken + " Say nothing else and add nothing before or after it, then stop and wait for the caller."
    if from_script:
        instruction = (
            "Begin the call now by opening exactly as your script says to start the call: use the opening "
            "line, the name and the persona your script gives you, word for word wherever it gives exact "
            "words. Do not use any other name or a sample greeting of your own. "
        )
        if ai_disclosure:
            instruction += (
                "Make clear in that opening that you are an AI assistant, in your script's own "
                "style, if the script's opening does not already say so. "
            )
        if notice:
            instruction += f"Right after the greeting, say once, briefly: {notice!r}. "
        return instruction + (
            "Follow your script on language and do not add a language question of your own."
        )
    # Same wording the bridge always used; only the example line and the
    # optional disclosure sentence vary.
    instruction = (
        "Begin the call now: open with a short, warm, natural greeting in Hindi - "
        f"something like {default_greeting_example(brand, ai_disclosure)!r} - adapted to "
        "match your persona and script. "
    )
    if ai_disclosure:
        instruction += "The greeting must make clear that you are an AI assistant. "
    if notice:
        instruction += f"Right after the greeting, say once, briefly: {notice!r}. "
    return instruction + (
        "Do not ask which language they want - just start the conversation in Hindi."
    )


_DERIVE_TIMEOUT_SECONDS = 6.0
_DERIVE_SYSTEM = (
    "You extract the opening line of a phone call from an agent's call script. Reply with ONLY the words the agent "
    "speaks first, nothing else: no quotes, no labels, no explanation. If the script gives an exact opening line, "
    "copy it word for word, in the same language and script. If it gives none, write one short, warm opening "
    "(at most two sentences, under 200 characters) in the script's own language, using the agent name and company "
    "the script gives. {disclosure}Do not ask a question about language."
)
_DISCLOSURE_NOTE = (
    "The opening MUST be a complete first utterance: a greeting, the agent's name and company, and an explicit "
    "statement that the agent is an AI assistant (e.g. 'main Work Assign ka AI assistant hoon'), in the script's "
    "own language and script. If the script's opening is long, shorten it to that (under 200 characters); never "
    "return only a name. "
)

_derived: OrderedDict[str, str | None] = OrderedDict()
_DERIVED_MAX = 64


def script_greeting_key(script_text: str, brand: str, ai_disclosure: bool) -> str:
    """Identity of one script version: any edit to the script (or the brand/disclosure setting) is a new key."""
    return hashlib.sha256(f"{brand}|{int(ai_disclosure)}|{script_text}".encode()).hexdigest()


def peek_script_greeting(script_text: str, brand: str, ai_disclosure: bool) -> str | None:
    """The already-derived opening for this exact script version, or None. Never calls the model."""
    return _derived.get(script_greeting_key(script_text, brand, ai_disclosure))


async def derive_script_greeting(script_text: str, brand: str, ai_disclosure: bool) -> str | None:
    """The opening line for this script version, derived once and reused until the script changes.
    None on any failure or unusable result: the call then opens live exactly as before."""
    key = script_greeting_key(script_text, brand, ai_disclosure)
    if key in _derived:
        return _derived[key]
    try:
        from apps.api.core.llm import chat_completion  # local: keeps this module importable without the SDK

        result = await asyncio.wait_for(
            chat_completion(
                [
                    {
                        "role": "system",
                        "content": _DERIVE_SYSTEM.format(disclosure=_DISCLOSURE_NOTE if ai_disclosure else ""),
                    },
                    {"role": "user", "content": script_text},
                ],
                temperature=0.0,
                max_tokens=160,
            ),
            timeout=_DERIVE_TIMEOUT_SECONDS,
        )
        candidate = (result.content or "").strip().strip("\"'")
        text = validate_greeting(candidate, require_disclosure=ai_disclosure)
    except Exception as exc:  # noqa: BLE001 - a derive failure must never affect a call
        logger.warning(
            "voice_script_greeting_derive_failed", exc_info=True, error=str(exc), candidate=locals().get("candidate")
        )
        return None  # not memoised: the next warm-up retries
    if text is None:
        return None
    _derived[key] = text
    while len(_derived) > _DERIVED_MAX:
        _derived.popitem(last=False)
    logger.info("voice_script_greeting_derived", chars=len(text))
    return text
