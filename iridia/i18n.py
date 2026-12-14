"""Translations for the window (gettext).

The window is in Proper English (British spelling): the strings in the code are American, and
iridia/data/locale/en_GB/LC_MESSAGES/iridia.mo (source: po/en_GB.po) swaps the spelling. The
daemon's log and the command line stay in American English.
"""

import gettext
import os

DOMAIN = "iridia"
LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "locale")
LANGUAGE = "en_GB"                   # the window's only translation: Proper English, British spelling

_tr = None


def setup():
    """Load the translation. The strings in the code are American English; this swaps in British spelling."""
    global _tr
    _tr = gettext.translation(DOMAIN, LOCALE_DIR, languages=[LANGUAGE], fallback=True)
    return current()


def current() -> str:
    """Code of the language in use ("en" when the translation is missing)."""
    if _tr is None:
        setup()
    info = _tr.info() if hasattr(_tr, "info") else {}
    lang = info.get("language", "") if isinstance(info, dict) else ""
    return lang or "en"


def _(text: str) -> str:
    if _tr is None:
        setup()
    return _tr.gettext(text)


def ngettext(singular: str, plural: str, n: int) -> str:
    if _tr is None:
        setup()
    return _tr.ngettext(singular, plural, n)


def pgettext(context: str, text: str) -> str:
    """Like _() but for a word that means different things in different places."""
    if _tr is None:
        setup()
    return _tr.pgettext(context, text)
