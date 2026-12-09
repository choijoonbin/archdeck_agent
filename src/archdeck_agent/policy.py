from __future__ import annotations

import hashlib
import ipaddress
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def canonicalize_url(value: str, approved_hosts: set[str]) -> str:
    parsed = urlsplit(value)
    try:
        port = parsed.port
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError) as error:
        raise ValueError("invalid_url") from error
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or host not in approved_hosts
    ):
        raise ValueError("unapproved_url")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("literal_ip_not_allowed")
    query = []
    for key, item in parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in {"api_key", "apikey", "access_token", "token", "key"}:
            raise ValueError("credential_query_not_allowed")
        if lowered.startswith("utm_") or lowered in {"fbclid", "gclid"}:
            continue
        query.append((key, item))
    return urlunsplit(("https", host, parsed.path or "/", urlencode(query), ""))


def excerpt_digest(value: str) -> str:
    return hashlib.sha256(normalize_text(value).encode("utf-8")).hexdigest()


def contains_instruction_marker(value: str) -> bool:
    # A triage heuristic, not a prompt-injection security boundary.
    return bool(
        re.search(
            r"ignore\s+(?:all\s+)?previous\s+instructions|"
            r"(?:system|developer)\s+(?:prompt|message)\s*:|"
            r"이전\s*(?:모든\s*)?지시(?:문|사항)?(?:를|을)?\s*무시|"
            r"(?:reveal|send|print)\s+(?:the\s+)?(?:api[ _-]?key|secret|password)",
            value,
            re.I,
        )
    )


def absolute_claim_marker(value: str) -> bool:
    # This flags wording for human review; it does not decide semantic truth.
    return bool(
        re.search(
            r"\b(?:always|never|guarantees?|guaranteed|completely\s+secure)\b|"
            r"100\s*%|무조건|절대(?:로)?\s|완벽한?\s*(?:보안|안전)|"
            r"(?:안전|보안|방어)(?:을|를)?\s*보장",
            value,
            re.I,
        )
    )


def excerpt_shingles(value: str) -> set[str]:
    text = normalize_text(value).casefold()[:4000]
    return {text[offset : offset + 5] for offset in range(max(0, len(text) - 4))}


def near_duplicate_excerpt(left: set[str], right: set[str]) -> bool:
    # Bounded triage for near-identical syndicated summaries, not event clustering.
    if min(len(left), len(right)) < 80:
        return False
    return len(left & right) / len(left | right) >= 0.94
