"""Read a rendered front configuration back and name the published routes it leaves unguarded.

The file may have been edited and the route table grows, so the configuration is parsed and every
route of `ummanu.web.routes.ROUTES` is checked, instead of asserting a template or a path list.

This is not a general Caddyfile parser. It knows site blocks, path and session-cookie matchers, nested
`handle`/`handle_path`/`route` blocks and the directives that end a request. A matcher it cannot reduce
to paths counts as matching every path, and any other directive, `import` included, is skipped. Neither
is reported, so an empty finding covers only configurations written in this grammar.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ummanu.webfront.caddyfile import SESSION_COOKIE_NAME

#: Directives that check the password; Caddy 2.8 renamed `basicauth` and kept the old spelling working.
GUARD_DIRECTIVES = frozenset({"basicauth", "basic_auth"})

#: Directives that answer a request; reaching one without a guard is the finding.
TERMINAL_DIRECTIVES = frozenset(
    {
        "abort",
        "acme_server",
        "error",
        "file_server",
        "forward_proxy",
        "php_fastcgi",
        "respond",
        "reverse_proxy",
        "static_response",
        "templates",
    }
)

#: Directives that carry their own block of directives, scoped to their matcher.
NESTING_DIRECTIVES = frozenset({"handle", "handle_path", "route"})
_SESSION_HEX = frozenset("0123456789abcdef")


class CaddyfileSyntaxError(ValueError):
    """The text handed in is not a Caddyfile this reader can account for."""


@dataclass(frozen=True)
class Directive:
    name: str
    args: tuple[str, ...] = ()
    block: tuple[Directive, ...] = ()


@dataclass(frozen=True)
class Site:
    """One site block: the addresses in its header and the directives in its body."""

    addresses: tuple[str, ...]
    directives: tuple[Directive, ...] = ()
    #: Matchers the block named, by their `@name`.
    matchers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Matchers that require a Cookie header in the shape of the generated session bearer.
    auth_matchers: frozenset[str] = field(default_factory=frozenset)


def parse(text: str) -> tuple[Site, ...]:
    """Site blocks, in order. The global options block carries no addresses and is dropped."""
    tokens = _tokenize(text)
    position = 0
    sites: list[Site] = []
    while position < len(tokens):
        while position < len(tokens) and tokens[position] == "\n":
            position += 1
        if position >= len(tokens):
            break
        header: list[str] = []
        while position < len(tokens) and tokens[position] not in ("{", "}"):
            if tokens[position] != "\n":
                header.append(tokens[position])
            position += 1
        if position >= len(tokens):
            raise CaddyfileSyntaxError(f"the block headed {' '.join(header)!r} never opens")
        if tokens[position] == "}":
            raise CaddyfileSyntaxError("a closing brace appears where a block header was expected")
        directives, position = _block(tokens, position + 1)
        addresses = tuple(part for part in " ".join(header).replace(",", " ").split() if part)
        if addresses:
            sites.append(
                Site(
                    addresses,
                    directives,
                    _named_matchers(directives),
                    _auth_matchers(directives),
                )
            )
    return tuple(sites)


def _named_matchers(directives: tuple[Directive, ...]) -> dict[str, tuple[str, ...]]:
    """`@name path /a /b*` and its block form, as the paths they match.

    A matcher without a path condition is recorded as matching everything, and conditions beside a path
    are ignored, so behind a guard directive either one overstates what is guarded.
    """
    matchers: dict[str, tuple[str, ...]] = {}
    for directive in directives:
        if not directive.name.startswith("@"):
            continue
        if directive.args and directive.args[0] == "path":
            matchers[directive.name] = tuple(directive.args[1:])
            continue
        paths: list[str] = []
        for inner in directive.block:
            if inner.name == "path":
                paths.extend(inner.args)
        matchers[directive.name] = tuple(paths) if paths else ("*",)
    return matchers


def _auth_matchers(directives: tuple[Directive, ...]) -> frozenset[str]:
    """Named Cookie matchers that require one concrete generated session bearer.

    Neither a Cookie header as such nor a wildcard bearer is authentication: only the renderer's shape,
    64 lowercase hex characters, counts. The secret's strength and origin are the renderer's.
    """
    found: set[str] = set()
    for directive in directives:
        if not directive.name.startswith("@"):
            continue
        clauses = (
            [directive.args] if directive.args else [(inner.name, *inner.args) for inner in directive.block]
        )
        for clause in clauses:
            if (
                len(clause) >= 3
                and clause[0] == "header"
                and clause[1].lower() == "cookie"
                and any(_is_session_cookie_pattern(value) for value in clause[2:])
            ):
                found.add(directive.name)
    return frozenset(found)


def _is_session_cookie_pattern(value: str) -> bool:
    prefix = f"*{SESSION_COOKIE_NAME}="
    if not value.startswith(prefix) or not value.endswith("*"):
        return False
    bearer = value[len(prefix) : -1]
    return len(bearer) == 64 and all(character in _SESSION_HEX for character in bearer)


def unguarded_routes(text: str, routes) -> tuple[str, ...]:
    """Every published route this configuration would answer without authenticating the owner.

    ``routes`` is the transport's route table. Each finding names the route and the site that serves it.
    """
    findings: list[str] = []
    sites = parse(text)
    for site in sites:
        if _only_redirects_to_https(site):
            continue
        for route in routes:
            pattern = getattr(route, "pattern", route)
            method = getattr(route, "method", "GET")
            if not _guards(site, _concrete(pattern)):
                findings.append(f"{method} {pattern} is answered unguarded by {' '.join(site.addresses)}")
    return tuple(findings)


def upstreams(text: str) -> tuple[str, ...]:
    """Every address this configuration proxies to, in order."""
    found: list[str] = []

    def walk(directives: tuple[Directive, ...]) -> None:
        for directive in directives:
            if directive.name == "reverse_proxy":
                found.extend(argument for argument in directive.args if not _is_matcher(argument))
            walk(directive.block)

    for site in parse(text):
        walk(site.directives)
    return tuple(found)


# -- deciding one path ---------------------------------------------------------------------------


def _guards(site: Site, path: str) -> bool:
    """Whether every answer this site would give for ``path`` comes after owner authentication."""
    return _walk(site, site.directives, path, guarded=False)


def _walk(site: Site, directives: tuple[Directive, ...], path: str, *, guarded: bool) -> bool:
    for directive in directives:
        if directive.name.startswith("@"):
            continue
        matcher = directive.args[0] if directive.args and _is_matcher(directive.args[0]) else "*"
        if not _matches(site, matcher, path):
            continue
        conditional_auth = matcher in site.auth_matchers
        now_guarded = guarded or conditional_auth
        if directive.name in GUARD_DIRECTIVES:
            guarded = True
            continue
        if directive.name in NESTING_DIRECTIVES:
            branch_guarded = _walk(site, directive.block, path, guarded=now_guarded)
            if conditional_auth:
                # A request without the bearer does not enter this branch: prove the branch, then keep
                # walking to prove the no-cookie fallback as well.
                if not branch_guarded:
                    return False
                continue
            # Path handles are exclusive: once one matches, what follows is irrelevant.
            return branch_guarded
        if directive.name == "redir":
            if conditional_auth:
                if not (now_guarded or _is_https_redirect(directive)):
                    return False
                continue
            return now_guarded or _is_https_redirect(directive)
        if directive.name in TERMINAL_DIRECTIVES:
            if conditional_auth:
                if not now_guarded:
                    return False
                continue
            return now_guarded
    # Nothing in this site answers this path: Caddy has nothing to serve, so nothing leaks.
    return True


def _only_redirects_to_https(site: Site) -> bool:
    """An `http://` block whose whole body is a redirect to https serves no content."""
    body = [directive for directive in site.directives if not directive.name.startswith("@")]
    return bool(body) and all(
        directive.name == "redir" and _is_https_redirect(directive) for directive in body
    )


def _is_https_redirect(directive: Directive) -> bool:
    targets = [argument for argument in directive.args if not _is_matcher(argument)]
    return bool(targets) and all(target.startswith("https://") for target in targets)


def _matches(site: Site, matcher: str, path: str) -> bool:
    if matcher == "*":
        return True
    if matcher.startswith("@"):
        patterns = site.matchers.get(matcher)
        if patterns is None:
            # Never guess what an undefined matcher matches.
            raise CaddyfileSyntaxError(f"{matcher} is used but never defined")
        return any(_path_matches(pattern, path) for pattern in patterns)
    if matcher.startswith("/"):
        return _path_matches(matcher, path)
    # Unknown matcher: treat it as matching, so a terminal directive behind it is still reported.
    return True


def _path_matches(pattern: str, path: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


def _is_matcher(token: str) -> bool:
    return token == "*" or token.startswith(("@", "/"))


def _concrete(pattern: str) -> str:
    """One concrete path a route pattern stands for: `/tasks/{ref}` becomes `/tasks/sample`."""
    parts = []
    for part in pattern.split("/"):
        parts.append("sample" if part.startswith("{") and part.endswith("}") else part)
    return "/".join(parts)


# -- tokens --------------------------------------------------------------------------------------


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        current = ""
        quote = ""
        for character in line:
            if quote:
                if character == quote:
                    quote = ""
                else:
                    current += character
                continue
            if character in "\"'":
                quote = character
                continue
            if character == "#" and not current:
                break
            if character in "{}":
                if current:
                    tokens.append(current)
                    current = ""
                tokens.append(character)
                continue
            if character.isspace():
                if current:
                    tokens.append(current)
                    current = ""
                continue
            current += character
        if current:
            tokens.append(current)
        tokens.append("\n")
    return tokens


def _block(tokens: list[str], position: int) -> tuple[tuple[Directive, ...], int]:
    """Read directives until the brace that closes this block."""
    directives: list[Directive] = []
    while True:
        if position >= len(tokens):
            raise CaddyfileSyntaxError("a block is never closed")
        token = tokens[position]
        if token == "\n":
            position += 1
            continue
        if token == "}":
            return tuple(directives), position + 1
        name = token
        position += 1
        args: list[str] = []
        block: tuple[Directive, ...] = ()
        while position < len(tokens) and tokens[position] not in ("{", "}", "\n"):
            args.append(tokens[position])
            position += 1
        if position < len(tokens) and tokens[position] == "{":
            block, position = _block(tokens, position + 1)
        directives.append(Directive(name, tuple(args), block))
