"""Finite MiniGG public query forms. Both ends use the same built-in name index."""

from bisect import bisect_left

SOURCE = "sayu_minigg"
MODULES = frozenset({"sayugs"})
HOST = "info.minigg.cn"
MAX_BODY = 1024 * 1024
LANGUAGES = ("CN", "CHT", "EN", "JP", "KR", "FR", "DE")
# Each endpoint references one category of names in the pinned source archive.
CATEGORIES = {
    "weapons": "weapons",
    "characters": "characters",
    "talents": "characters",
    "constellations": "characters",
    "artifacts": "artifacts",
    "enemies": "enemies",
}


def names_for(endpoint):
    try:
        if __package__:
            from .catalog_index import NAMES
        else:
            from catalog_index import NAMES
    except ImportError as exc:
        raise ValueError("public catalog index is unavailable") from exc
    return NAMES[CATEGORIES[endpoint]]


def query_for(selector):
    """Reconstruct the actual HTTP fields without accepting free-text input."""
    if type(selector) is not list or len(selector) != 5:
        raise ValueError("invalid catalog selector")
    endpoint, position, language, form, value = selector
    if (
        type(endpoint) is not str
        or endpoint not in CATEGORIES
        or language not in LANGUAGES
    ):
        raise ValueError("unknown catalog category or language")
    names = names_for(endpoint)
    if type(position) is not int or not 0 <= position < len(names):
        raise ValueError("unknown catalog entity")
    query = [
        ("query", names[position]),
        ("queryLanguages", "CN"),
        ("resultLanguage", language),
    ]
    if form == "plain" and value is None:
        pass
    elif form == "costs" and endpoint in ("weapons", "characters") and value is None:
        query.append(("Costs" if endpoint == "characters" else "costs", "true"))
    elif (
        form == "stats"
        and endpoint in ("weapons", "characters")
        and type(value) is int
        and 1 <= value <= 90
    ):
        query.append(("stats", str(value)))
    elif (
        form == "c"
        and endpoint == "constellations"
        and type(value) is int
        and 1 <= value <= 6
    ):
        query.append(("c", str(value)))
    else:
        raise ValueError("unsupported catalog query form")
    return "/" + endpoint, tuple(query)


def selector_for(endpoint, name, query_language, result_language, flags):
    endpoint = endpoint.removeprefix("/")
    if endpoint not in CATEGORIES or query_language != "CN" or type(name) is not str:
        raise ValueError("unsupported catalog query")
    names = names_for(endpoint)
    index = bisect_left(names, name)
    if index == len(names) or names[index] != name:
        raise ValueError("name outside pinned public catalog")
    form, value = "plain", None
    if flags:
        if len(flags) != 1:
            raise ValueError("unsupported catalog options")
        form, value = next(iter(flags.items()))
        if form == ("Costs" if endpoint == "characters" else "costs") and value is True:
            form, value = "costs", None
        elif form not in ("stats", "c"):
            raise ValueError("unsupported catalog options")
    selector = [endpoint, index, result_language, form, value]
    query_for(selector)
    return selector
