"""Which functions send an HTTP request: the platform's own, and the packages known as clients.

That axios sends a request stands in no code of the project, so it stands here, each row with the package's documentation.
A row counts only for a function that a resolved import leads to (``_Walker.origin``), never for a name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

VERBS: Mapping[str, str] = MappingProxyType({m.lower(): m for m in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")})
_STEP = re.compile(r"(\w+)\(\)(?:\.|$)")


@dataclass(frozen=True)
class Client:
    """How one package is called. A call gives the address first and its options after it, ``method`` among them."""

    docs: str
    functions: tuple[str, ...] = ("",)  # the exports that send; "" is the default export, or the module itself
    verbs: Mapping[str, str] = field(default_factory=dict)  # a member of such an export that names the method
    also: tuple[str, ...] = ()  # members called as the export is
    makers: tuple[str, ...] = ()  # members that give another client like the export
    base: tuple[str, ...] = ()  # the options, of a maker or of a call, that hold the base address
    resolved: tuple[str, ...] = ()  # those of them that an address is resolved against, as a browser does it, and not appended to
    defaults: str = ""  # the member of a client that holds options which may be set later
    bodied: tuple[str, ...] = ()  # members that take the body between the address and the options
    config: bool = False  # the options may come alone, with the address in ``url``

    def sends(self, way: str) -> tuple[str | None, bool] | None:
        """For the way to a function (``default.create().get``): its method, None where the options say it, and whether a
        maker gave the client. None when the function sends nothing."""
        way = re.sub(r"^(?:default|\*)(?:\.|$)", "", way)  # "*" is the module itself: ``require("node-fetch")``
        for function in self.functions:
            if way != function and function and not way.startswith(f"{function}."):
                continue
            rest, made = way[len(function) :].removeprefix("."), False
            while (step := _STEP.match(rest)) is not None and step[1] in self.makers:
                rest, made = rest[step.end() :], True
            if rest in self.verbs or not rest or rest in self.also:
                return self.verbs.get(rest), made
        return None


_FETCH = "https://developer.mozilla.org/docs/Web/API/Window/fetch"

#: The platform's own functions, by the name of the global.
GLOBALS: Mapping[str, Client] = MappingProxyType(dict.fromkeys(("fetch", "window.fetch", "self.fetch"), Client(_FETCH)))

#: Packages, by the specifier of their import.
PACKAGES: Mapping[str, Client] = MappingProxyType(
    {
        "axios": Client(
            "https://axios-http.com/docs/api_intro",
            verbs=VERBS,
            also=("request",),
            makers=("create",),
            base=("baseURL",),
            defaults="defaults",
            bodied=("post", "put", "patch"),
            config=True,
        ),
        "ky": Client(
            "https://github.com/sindresorhus/ky#api",
            verbs=VERBS,
            makers=("create", "extend"),
            base=("prefixUrl", "prefix", "baseUrl"),
            resolved=("baseUrl",),
        ),
        "got": Client(
            "https://github.com/sindresorhus/got/blob/main/documentation/2-options.md",
            functions=("", "got"),
            verbs=VERBS,
            makers=("extend",),
            base=("prefixUrl",),
            defaults="defaults.options",
            config=True,
        ),
        "ofetch": Client(
            "https://github.com/unjs/ofetch#readme",
            functions=("ofetch", "$fetch"),
            also=("raw", "native"),
            makers=("create",),
            base=("baseURL",),
        ),
        "undici": Client("https://undici.nodejs.org/#/docs/api/Fetch", functions=("fetch", "request")),
        "node-fetch": Client("https://github.com/node-fetch/node-fetch#api"),
        "cross-fetch": Client("https://github.com/lquixada/cross-fetch#api", functions=("fetch", "")),
        "superagent": Client("https://forwardemail.github.io/superagent/", verbs={**VERBS, "del": "DELETE"}),
        "@microsoft/fetch-event-source": Client("https://github.com/Azure/fetch-event-source#readme", functions=("fetchEventSource",)),
        **dict.fromkeys(
            ("http", "https", "node:http", "node:https"),
            Client("https://nodejs.org/api/http.html#httprequesturl-options-callback", functions=("request",), verbs={}),
        ),
    }
)
