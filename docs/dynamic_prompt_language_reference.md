# Northmere Dynamic Prompt — Language Reference

A prompt combines literal text with choices, reusable definitions and conditional content. All declarations belong before the prompt body; no separator is required. The same source, seed and sampling mode reproduce the same result.

## Choices and tags

| Syntax | Meaning |
| --- | --- |
| `{red \| blue}` | Select one alternative |
| `{red @3 \| blue @1}` | Weighted choice (3:1) |
| `{small \| {medium \| large}}` | Nested choice |
| `{glasses \| }` | Optional text |
| `{day => sunny \| night => moonlit}` | Assign a tag and emit text |
| `{a, b => text \| _ => other}` | Assign multiple tags or none (`_`) |
| `?day{warm light}` | Include text when `day` is active |

Choices require at least two alternatives. Weights follow the branch text, separated by whitespace, and must be positive integers or decimals (default `1`). Whitespace around alternatives is trimmed.

Tags are not printed. Every branch of a tagged choice must use `=>`. Conditions test a single tag or decision selector, regardless of where it is established in the prompt. Conditional content may contain choices but cannot assign new tags.

## Templates and shared decisions

```text
let color = {red | blue}
choose setting = {studio @2 | garden}

A $color shirt and a $color hat?setting.studio{ indoors}?setting.garden{ outdoors}.
```

`let` defines reusable content. Each `$color` reference is sampled independently, so the shirt and hat can have different colors.

`choose` selects one option for the entire generation without emitting text. The selected option is available as a tag-like selector, such as `setting.studio`. A decision has at least two distinct identifier options, with optional weights.

## Constraints and preferences

```text
choose setting = {studio | garden}
require setting.garden -> !flash
prefer setting.studio & flash * 3

?setting.studio{Indoors}?setting.garden{Outdoors}, {flash => direct flash | _ => soft light}.
```

`require A -> B` means that whenever `A` is true, `B` must also be true. Here, flash is excluded in the garden.

`prefer A * weight` multiplies the relative weight of outcomes satisfying `A`. Factors above `1` favor those outcomes; factors between `0` and `1` discourage them. Matching factors multiply together.

Both rules support `!` (NOT), `&` (AND) and `|` (OR), in that order of precedence. Use parentheses for grouping. Approximate sampling enforces constraints but may differ from exact probabilities.

## Constants, functions and expressions

```text
const count: int = 2
fn light(tone: text = "soft") = $tone lighting

$light(), $light("warm"), ${count + 1} flowers.
```

`const` defines an immutable typed literal. `$count` inserts its value. `fn` defines reusable prompt content with typed parameters and optional literal defaults. Functions are called with `$name(...)` and may call other functions or contain choices.

| Type | Literal examples |
| --- | --- |
| `text` | `"soft"`, `'warm'` |
| `int` | `2`, `-1` |
| `float` | `1.5`, `2.0` |
| `bool` | `True`, `False` |

Arguments are positional. Text parameters also accept `$references` and function calls. Boolean values render as `true` or `false`.

`${expression}` inserts a computed value. Expressions can use simple constant names and literal-valued parameters, but not sampled text or tags.

| Expressions | Supported syntax |
| --- | --- |
| Arithmetic | `+ - * / // %` |
| Comparison | `== != < <= > >=` |
| Logic | `and or not` |
| Conditional | `a if condition else b` |
| Built-ins | `upper`, `lower`, `title`, `len`, `str`, `int`, `float`, `abs`, `round`, `min`, `max` |

## Names, comments and escaping

- Names are case-sensitive and match `[A-Za-z][A-Za-z0-9_]*`. Templates, constants and functions also accept dotted names, such as `scene.light`.
- References and rule symbols must be defined. Duplicate declarations and recursive expansions are not supported.
- Full-line comments begin with `#` in declarations and `//` in the prompt body. Inline comments are not supported.
- Escapes: `\{` `\}` `\|` `\$` `\?` `\@` `\/` `\=` `\\`.

## Example

```text
choose setting = {studio @2 | garden}
let color = {red | blue}
const count: int = 2
fn light(tone: text = "soft") = $tone lighting
require setting.garden -> !flash
prefer setting.studio & flash * 3

Portrait?setting.studio{ indoors}?setting.garden{ outdoors},
$color shirt, $color hat, {flash => direct flash | _ => $light()}, ${count + 1} flowers.
```

Possible output:

```text
Portrait outdoors,
red shirt, blue hat, soft lighting, 3 flowers.
```
