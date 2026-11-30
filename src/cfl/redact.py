"""Masks secrets in a line before it is written to a step's log. For log lines only: it is a best-effort
filter for text we show, never a way to make data safe to store or send."""

import re

MASK = "***"

_NAME = r"[\w.-]*(?:token|secret|password|passwd|api_key|api-key|apikey|credential)[\w.-]*"
_VALUE = r"\"[^\"]*\"|'[^']*'|[^\s\"']+"

_AUTHORIZATION = re.compile(r"(\bAuthorization\s*:\s*(?:Bearer|Basic|token)\s+)[^\s\"']+", re.IGNORECASE)
_NAMED = re.compile(rf"({_NAME}[\"']?\s*[=:]\s*)(?:{_VALUE})", re.IGNORECASE)
_SHAPES = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_\w{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|lin_(?:api|oauth)_\w{20,}"
)
_URL_CREDENTIALS = re.compile(r"([A-Za-z][\w+.-]*://)[^\s/@:]+:[^\s/@]+@")


def redact(text: str) -> str:
    if "-----BEGIN" in text and "PRIVATE KEY" in text:
        return MASK
    text = _URL_CREDENTIALS.sub(rf"\1{MASK}@", text)
    text = _SHAPES.sub(MASK, text)
    text = _AUTHORIZATION.sub(rf"\1{MASK}", text)
    return _NAMED.sub(rf"\1{MASK}", text)
