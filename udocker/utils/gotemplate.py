# -*- coding: utf-8 -*-
"""Tiny subset of Go text/template used by the docker --format options.

Supports the constructs docker users type most often:
  {{.Field}}, {{.Nested.Field}}, {{json .}}, {{json .Field}},
  {{if}}/{{else}}/{{end}}, {{with}}, {{range}}/{{else}}/{{end}},
  {{print}}/{{println}}/{{printf}}, trim markers and pipelines.
Variables: {{$x := .Field}}, {{$x = ...}}, {{range $i, $v := .List}} and
`$`/`$.Field` for the root data; names stay visible after the block
(scoping is flatter than Go's).
Functions: json, print, println, printf, lower, upper, title, split, join,
pad, truncate, len, index, eq, ne, lt, le, gt, ge, and, or, not.
printf has the verbs v, s, q, d, i, f, e, g, x, X, o, b, c, t with flags,
width and precision; argument indexes and EXTRA/MISSING markers are not
emulated.
Not supported: html/js/urlquery, `{{block}}` and `{{template}}`.
Unknown paths render docker's "<no value>". Tab and newline escapes in the
template text are converted, as docker does for CLI templates.
"""

import json
import re

NO_VALUE = "<no value>"

BLOCKS = ("if", "range", "with")

DECLARATION = re.compile(
    r"^\s*(\$[A-Za-z0-9_]+(?:\s*,\s*\$[A-Za-z0-9_]+)*)\s*(?::=|=)\s*(.+)$",
    re.S)

PRINTF_SPEC = re.compile(r"([-+ #0]*)([0-9]*)(?:\.([0-9]+))?([a-zA-Z%])")

PRINTF_VERBS = {"v": "s", "s": "s", "q": "s", "t": "s", "b": "s",
                "d": "d", "i": "d", "f": "f", "e": "e", "g": "g",
                "x": "x", "X": "X", "o": "o", "c": "c"}


def _declaration(expression):
    """Split an action into its variable names and the value expression"""
    match = DECLARATION.match(expression)
    if not match:
        return ([], expression)
    names = re.findall(r"\$[A-Za-z0-9_]+", match.group(1))
    return (names, match.group(2))


def _variable(token, scope):
    """Value of a template variable, the bare `$` being the root data"""
    (name, separator, path) = token.partition(".")
    value = scope.get(name, NO_VALUE)
    if separator and value is not NO_VALUE:
        return _resolve(value, path)
    return value


def _bind(scope, names, key, value):
    """Set the variables of a range action for one iteration"""
    if not names:
        return
    scope[names[0]] = key
    for name in names[1:]:
        scope[name] = value


def _resolve(data, path):
    """Walk a dotted path through nested mappings

    docker templates name the Go struct fields (APIVersion), while the JSON
    keys are lower camel case (ApiVersion); a case-folded match accepts both.
    """
    current = data
    for key in path.split("."):
        if not key:
            continue
        if not isinstance(current, dict):
            return NO_VALUE
        if key in current:
            current = current[key]
            continue
        folded = dict((name.lower(), name) for name in current
                      if isinstance(name, str))
        if key.lower() in folded:
            current = current[folded[key.lower()]]
            continue
        return NO_VALUE
    return current


def _text(value):
    """Render one resolved value the way docker templates do"""
    if value is NO_VALUE:
        return NO_VALUE
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return NO_VALUE
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return str(value)


def _truthy(value):
    """Go template truthiness: zero values are false"""
    if value is None or value is NO_VALUE or value is False:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, (str, list, tuple, dict)):
        return bool(value)
    return True


def _iterable(value):
    """Range pairs: sorted map keys, list indexes, None when scalars"""
    if isinstance(value, dict):
        return [(key, value[key]) for key in sorted(value, key=str)]
    if isinstance(value, (list, tuple)):
        return list(enumerate(value))
    return None


def _quoted_end(expression, start):
    """Index of the quote closing the string that starts at start"""
    quote = expression[start]
    index = start + 1
    while index < len(expression):
        if quote == '"' and expression[index] == "\\":
            index += 2
            continue
        if expression[index] == quote:
            return index
        index += 1
    return len(expression)


def _tokens(expression):
    """Split a template expression into words, strings and punctuation"""
    tokens = []
    index = 0
    while index < len(expression):
        char = expression[index]
        if char.isspace():
            index += 1
            continue
        if char in "|()":
            tokens.append(char)
            index += 1
            continue
        if char in ('"', "`"):
            end = _quoted_end(expression, index)
            tokens.append(("str", expression[index + 1:end], char))
            index = end + 1
            continue
        start = index
        while index < len(expression):
            char = expression[index]
            if char in "|()" or char.isspace():
                break
            index += 1
        tokens.append(("word", expression[start:index]))
    return tokens


def _literal(word):
    """Value of a bare expression word that is not a path or function"""
    if word == "true":
        return True
    if word == "false":
        return False
    if word in ("nil", "null"):
        return None
    if re.match(r"^-?[0-9]+$", word):
        return int(word)
    if re.match(r"^-?[0-9]+\.[0-9]+$", word):
        return float(word)
    return NO_VALUE


def _func_json(value):
    """json: compact JSON of one value"""
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _func_print(*args):
    """print: concatenate the operands"""
    return "".join(_text(arg) for arg in args)


def _func_println(*args):
    """println: space separated operands and a newline"""
    return " ".join(_text(arg) for arg in args) + "\n"


def _func_printf(template, *args):
    """printf: fmt.Sprintf with the verbs docker templates type"""
    if not isinstance(template, str):
        return NO_VALUE
    output = []
    rest = list(args)
    index = 0
    while index < len(template):
        if template[index] != "%":
            output.append(template[index])
            index += 1
            continue
        match = PRINTF_SPEC.match(template, index + 1)
        if not match:
            output.append("%")
            index += 1
            continue
        index = match.end()
        if match.group(4) == "%":
            output.append("%")
            continue
        value = rest.pop(0) if rest else NO_VALUE
        output.append(_printf_verb(match, value))
    return "".join(output)


def _printf_verb(match, value):
    """One printf verb applied to one value with its flags and width"""
    (flags, width, precision, verb) = match.groups()
    spec = "%" + flags + width + (("." + precision) if precision else "")
    item = _printf_value(verb, value)
    try:
        return (spec + PRINTF_VERBS.get(verb, "s")) % (item,)
    except (TypeError, ValueError):
        return (spec + "s") % (_text(item),)


def _printf_value(verb, value):
    """The argument of a printf verb, converted the way Go does"""
    if verb == "q":
        return json.dumps(_text(value))
    if verb == "t":
        return "true" if _truthy(value) else "false"
    if verb == "v":
        return _text(value)
    if verb == "b":
        try:
            return format(int(value), "b")
        except (TypeError, ValueError):
            return _text(value)
    return value


def _func_lower(value):
    """lower: lowercase text"""
    return _text(value).lower()


def _func_upper(value):
    """upper: uppercase text"""
    return _text(value).upper()


def _func_title(value):
    """title: uppercase the first letter of every word"""
    return re.sub(r"\b([a-z])", lambda match: match.group(1).upper(),
                  _text(value))


def _func_split(value, separator):
    """split: split text into a list"""
    if not isinstance(value, str):
        return NO_VALUE
    return value.split(separator)


def _func_join(value, separator):
    """join: join a list or a mapping with a separator"""
    if isinstance(value, dict):
        items = [value[key] for key in sorted(value, key=str)]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return NO_VALUE
    return separator.join(_text(item) for item in items)


def _func_pad(value, prefix, suffix):
    """pad: spaces before and after a non empty text"""
    text = _text(value)
    if not text:
        return text
    return " " * int(prefix) + text + " " * int(suffix)


def _func_truncate(value, length):
    """truncate: cut text to a maximum length"""
    return _text(value)[:int(length)]


def _func_len(value):
    """len: length of text, a list or a mapping"""
    if isinstance(value, (str, list, tuple, dict)):
        return len(value)
    return NO_VALUE


def _func_index(value, *keys):
    """index: item of a list, a text or a mapping"""
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key, NO_VALUE)
        elif isinstance(value, (list, tuple, str)):
            try:
                value = value[int(key)]
            except (TypeError, ValueError, IndexError):
                return NO_VALUE
        else:
            return NO_VALUE
        if value is NO_VALUE:
            return NO_VALUE
    return value


def _func_eq(*args):
    """eq: true when the first value equals any of the others"""
    if len(args) < 2:
        return NO_VALUE
    return any(args[0] == arg for arg in args[1:])


def _func_ne(first, second):
    """ne: true when the two values differ"""
    return not first == second


def _func_lt(first, second):
    """lt: first lower than second"""
    return first < second


def _func_le(first, second):
    """le: first lower or equal to second"""
    return first <= second


def _func_gt(first, second):
    """gt: first greater than second"""
    return first > second


def _func_ge(first, second):
    """ge: first greater or equal to second"""
    return first >= second


def _func_and(*args):
    """and: first false operand, otherwise the last operand"""
    result = NO_VALUE
    for arg in args:
        result = arg
        if not _truthy(arg):
            return arg
    return result


def _func_or(*args):
    """or: first true operand, otherwise the last operand"""
    result = NO_VALUE
    for arg in args:
        result = arg
        if _truthy(arg):
            return arg
    return result


def _func_not(value):
    """not: negation of the Go template truthiness"""
    return not _truthy(value)


FUNCTIONS = {
    "json": _func_json,
    "print": _func_print,
    "println": _func_println,
    "printf": _func_printf,
    "lower": _func_lower,
    "upper": _func_upper,
    "title": _func_title,
    "split": _func_split,
    "join": _func_join,
    "pad": _func_pad,
    "truncate": _func_truncate,
    "len": _func_len,
    "index": _func_index,
    "eq": _func_eq,
    "ne": _func_ne,
    "lt": _func_lt,
    "le": _func_le,
    "gt": _func_gt,
    "ge": _func_ge,
    "and": _func_and,
    "or": _func_or,
    "not": _func_not,
}

PLAIN_ARGUMENT_FUNCTIONS = ("print", "println", "and", "or", "not")


def _call(name, args):
    """Apply one template function to evaluated arguments"""
    function = FUNCTIONS.get(name)
    if function is None:
        return NO_VALUE
    if name not in PLAIN_ARGUMENT_FUNCTIONS and \
            any(arg is NO_VALUE for arg in args):
        return NO_VALUE
    try:
        return function(*args)
    except (TypeError, ValueError, IndexError, KeyError):
        return NO_VALUE


def _function_name(token):
    """Function name of a command token, empty when it is not one"""
    if not isinstance(token, tuple) or token[0] != "word":
        return ""
    return token[1] if token[1] in FUNCTIONS else ""


def _parse_term(tokens, pos, data, scope):
    """Evaluate one operand of a command"""
    token = tokens[pos]
    if token == "(":
        (value, pos) = _parse_pipeline(tokens, pos + 1, data, scope)
        if pos < len(tokens) and tokens[pos] == ")":
            pos += 1
        return (value, pos)
    if isinstance(token, tuple):
        value = token[1]
        if token[0] == "str":
            if token[2] == '"':
                value = re.sub(r"\\(.)", r"\1", value)
            return (value, pos + 1)
        token = value
    if token.startswith("$"):
        return (_variable(token, scope), pos + 1)
    if token == "." or token.startswith("."):
        return (_resolve(data, token[1:]), pos + 1)
    return (_literal(token), pos + 1)


def _parse_command(tokens, pos, data, scope):
    """Parse one command: a function call or a single operand"""
    if pos >= len(tokens):
        return ("", [], pos)
    name = _function_name(tokens[pos])
    if name:
        pos += 1
        args = []
        while pos < len(tokens) and tokens[pos] not in ("|", ")"):
            (value, pos) = _parse_term(tokens, pos, data, scope)
            args.append(value)
        return (name, args, pos)
    (value, pos) = _parse_term(tokens, pos, data, scope)
    if pos < len(tokens) and tokens[pos] not in ("|", ")"):
        while pos < len(tokens) and tokens[pos] not in ("|", ")"):
            (dummy, pos) = _parse_term(tokens, pos, data, scope)
        return ("", [NO_VALUE], pos)
    return ("", [value], pos)


def _parse_pipeline(tokens, pos, data, scope):
    """Evaluate a pipeline, feeding each result as the last argument"""
    if pos >= len(tokens):
        return (NO_VALUE, pos)
    (name, args, pos) = _parse_command(tokens, pos, data, scope)
    if name:
        value = _call(name, args)
    else:
        value = args[0] if args else NO_VALUE
    while pos < len(tokens) and tokens[pos] == "|":
        (name, args, pos) = _parse_command(tokens, pos + 1, data, scope)
        if not name:
            value = NO_VALUE
            continue
        value = _call(name, args + [value])
    return (value, pos)


def _evaluate_expression(expression, data, scope):
    """Evaluate one action, running its "$x := value" declaration"""
    (names, body) = _declaration(expression)
    (value, dummy) = _parse_pipeline(_tokens(body), 0, data, scope)
    for name in names:
        scope[name] = value
    return value


def _words(action):
    """Split an action into its keyword and the remainder"""
    parts = action.split(None, 1)
    if not parts:
        return ("", "")
    return (parts[0], parts[1] if len(parts) > 1 else "")


def _expression(expression, data, scope):
    """Render the inside of one {{...}} placeholder"""
    if expression in ("else", "end"):
        return ""
    (names, dummy) = _declaration(expression)
    if names:
        _evaluate_expression(expression, data, scope)
        return ""
    return _text(_evaluate_expression(expression, data, scope))


def _tokenize(template):
    """Split a template into text and action tokens"""
    tokens = []
    trim = False
    index = 0
    while True:
        start = template.find("{{", index)
        if start < 0:
            text = template[index:]
            if trim:
                text = text.lstrip()
            if text:
                tokens.append(("text", text))
            return tokens
        text = template[index:start]
        if trim:
            text = text.lstrip()
        end = template.find("}}", start)
        if end < 0:
            tokens.append(("text", text + template[start:]))
            return tokens
        action = template[start + 2:end]
        if action[:1] == "-" and action[1:2].isspace():
            text = text.rstrip()
            action = action[1:]
        trim = action[-1:] == "-" and action[-2:-1].isspace()
        if trim:
            action = action[:-1]
        if text:
            tokens.append(("text", text))
        tokens.append(("action", action.strip()))
        index = end + 2


def _parse(tokens, pos, stops):
    """Parse tokens until an action naming one of the stop words"""
    nodes = []
    while pos < len(tokens):
        (kind, value) = tokens[pos]
        if kind == "text":
            nodes.append(("text", value))
            pos += 1
            continue
        (head, dummy) = _words(value)
        if head in stops:
            return nodes, pos, head
        if head in BLOCKS:
            node, pos = _block(tokens, pos)
            nodes.append(node)
            continue
        nodes.append(("action", value))
        pos += 1
    return nodes, pos, ""


def _block(tokens, pos, head=None, rest=None):
    """Parse one if/with/range block and its optional else branch"""
    if head is None:
        (head, rest) = _words(tokens[pos][1])
        pos += 1
    body, pos, term = _parse(tokens, pos, ("else", "end"))
    if term != "else":
        return (head, rest.strip(), body, []), (pos + 1 if term else pos)
    (word, deeper) = _words(_words(tokens[pos][1])[1])
    if word == "if":
        node, pos = _block(tokens, pos + 1, "if", deeper)
        return (head, rest.strip(), body, [node]), pos
    alt, pos, term = _parse(tokens, pos + 1, ("end",))
    return (head, rest.strip(), body, alt), (pos + 1 if term else pos)


def _evaluate(nodes, data, scope):
    """Render a parsed node list against one data record"""
    parts = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            parts.append(node[1])
            continue
        if kind == "action":
            parts.append(_expression(node[1], data, scope))
            continue
        if kind == "range":
            (names, body) = _declaration(node[1])
            items = _iterable(_evaluate_expression(body, data, scope))
            if items:
                inner = dict(scope)
                for (key, item) in items:
                    _bind(inner, names, key, item)
                    parts.append(_evaluate(node[2], item, inner))
            else:
                parts.append(_evaluate(node[3], data, scope))
            continue
        value = _evaluate_expression(node[1], data, scope)
        if kind == "with" and _truthy(value):
            parts.append(_evaluate(node[2], value, scope))
        elif kind == "if" and _truthy(value):
            parts.append(_evaluate(node[2], data, scope))
        else:
            parts.append(_evaluate(node[3], data, scope))
    return "".join(parts)


def render(template, data):
    """Render every placeholder of a template with one data record"""
    if not isinstance(template, str):
        return ""
    text = template.replace("\\t", "\t").replace("\\n", "\n")
    (nodes, dummy, dummy) = _parse(_tokenize(text), 0, ())
    return _evaluate(nodes, data, {"$": data})


def _label(name):
    """Header label for a template field: Names -> NAMES, CreatedAt ->
    CREATED AT"""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name))
    return spaced.upper()


def _header_label(column):
    """Table header for one template column"""
    found = re.findall(r"\{\{\s*(\.[A-Za-z0-9_.]+)\s*\}\}", column)
    if not found:
        found = re.findall(r"\{\{[^}]*?\.([A-Za-z0-9_.]+)", column)
    if not found:
        return column.strip()
    return _label(found[-1].split(".")[-1])


def render_table(template, records):
    """Render a docker 'table {{.A}}\t{{.B}}' template with a header"""
    text = template
    if text.startswith("table "):
        text = text[len("table "):]
    columns = text.replace("\\t", "\t").split("\t")
    header = [_header_label(column) for column in columns]
    rows = []
    for record in records:
        rendered = render("\t".join(columns), record)
        rows.append(rendered.split("\t"))
    widths = [len(cell) for cell in header]
    for row in rows:
        for (index, cell) in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(cell))
    lines = []
    lines.append("   ".join(cell.ljust(widths[index])
                            for (index, cell) in enumerate(header)))
    for row in rows:
        cells = [cell.ljust(widths[index]) for (index, cell) in
                 enumerate(row) if index < len(widths)]
        lines.append("   ".join(cells).rstrip())
    return "\n".join(lines)
