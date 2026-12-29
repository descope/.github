#!/usr/bin/env python3
"""Fail on automated installs that are not lockfile-strict.

Reads files only: it never runs a package manager and never executes a scanned file.
"""

import argparse
import bisect
import fnmatch
import os
import re
import sys

SKIP_DIRS = {".git", "node_modules", "vendor"}
LOCKFILES = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
}
COMMAND_FILES = ("Dockerfile", "Dockerfile.*", "*.dockerfile", "Makefile", "GNUmakefile",
                 "*.mk", "vercel.json", "netlify.toml")
GITHUB_FILES = ("*.yml", "*.yaml", "*.sh")
ALLOW_FILE = ".lockfile-lint-allow"

MESSAGES = {
    "E1": ("error", "npm-install: `npm install` can change the lockfile. Use `npm ci`."),
    "E2": ("error", "yarn-not-frozen: use `yarn install --frozen-lockfile` (Yarn 1) "
                    "or `yarn install --immutable` (Yarn 2+)."),
    "E3": ("error", "pnpm-not-frozen: use `pnpm install --frozen-lockfile`."),
    "E4": ("error", "bun-not-frozen: use `bun install --frozen-lockfile` or `bun ci`."),
    "E5": ("error", "no-lockfile: no lockfile in this directory or a parent. "
                    "Create one with your package manager and commit it."),
    "W1": ("warning", "ignore-scripts: `npm ci` runs dependency install scripts. "
                      "Add `--ignore-scripts` if the build does not need them."),
}

ALLOW_COMMENT = re.compile(r"#\s*lockfile-lint:\s*allow\s+(\S.*?)\s*$")
# Quoted strings are matched first so that a `#` inside them does not start a comment.
QUOTED_OR_COMMENT = re.compile(r""""(?:\\.|[^"\\])*"|'[^']*'|((?<!\S)#.*)""")
ECHO = re.compile(r"""(?<![\w./-])echo(?![\w./-])(?:"(?:\\.|[^"\\])*"|'[^']*'|[^&;|"'])*""")
REDIRECT = re.compile(r"""\d*&?>>?\s*&?[^\s;&|"'()]*|<\s*[^\s;&|"'()]+""")
SEPARATOR = re.compile(r"""&&|\|\||[;|&"'`()]""")
QUOTED = re.compile(r""""(?:\\.|[^"\\])*"|'[^']*'""")
# Text before a quoted string that makes the string a command: `sh -c`, `run:`, `"installCommand":`.
COMMAND_STRING = re.compile(r"""(?:\s-\w*c\s+|\beval\s+|(?:\brun|command)["']?\s*[:=]\s*)$""", re.I)
# A `>` block scalar: YAML joins its equally indented lines with spaces.
FOLDED = re.compile(r"(\s*(?:-\s+)?)[\w.-]+:\s+>[-+\d]*\s*$")
# Exec form: `RUN ["npm", "install"]`.
EXEC_FORM = re.compile(r"""\[\s*"[^"]*"(?:\s*,\s*"[^"]*")*\s*\]""")
TOOL = re.compile(r"[@+-]*(npm|pnpm|yarn|bun)(?:@[\w.-]+)?")
# Text that may stand before a bare `yarn` for it to be a command, not a word.
YARN_PREFIX = re.compile(
    r"""(?:^|&&|;|\|\||\bRUN\s|\s-c\s+["']|(?:^|[\s"{,])(?:run|installCommand"?|command)\s*[:=]\s*["']?)"""
    r"""\s*(?:(?:sudo|then|do|else|corepack|[A-Za-z_]\w*=[^\s;&|"']*)\s+)*$"""
)
VALUE_FLAGS = {
    "--prefix", "-C", "--dir", "--cwd", "--filter", "-F", "--registry", "--workspace",
    "--omit", "--include", "--cache", "--userconfig", "--loglevel", "--location", "--tag",
    "--install-strategy", "--reporter", "--network-timeout", "--network-concurrency",
    "--cache-folder", "--modules-folder", "--mutex", "--fetch-retries", "--fetch-timeout",
    "--maxsockets",
}
YAML_LABEL = re.compile(r"\s*(?:-\s+)?(?:name|description):")


def split_args(tool, tokens):
    """Split the tokens after the tool name into (flags, positionals)."""
    flags, positionals = [], []
    tokens = iter(tokens)
    for token in tokens:
        if token.startswith("#"):
            break
        if token.startswith("-"):
            flags.append(token)
            if token in VALUE_FLAGS or (token == "-w" and tool == "npm"):
                value = next(tokens, "")
                if token == "--location":
                    flags.append(f"{token}={value}")
        elif token not in ("true", "false"):  # `--fund false`: a flag value, not a package
            positionals.append(token)
    return flags, positionals


def classify(tool, tokens, prefix):
    """Return the rule that the command `tool tokens...` breaks, or None."""
    flags, positionals = split_args(tool, tokens)
    if {"-g", "--global", "--location=global"} & set(flags):
        return None
    subcommand = positionals[0] if positionals else None
    frozen = bool({"--frozen-lockfile", "--frozen-lockfile=true"} & set(flags))
    if tool == "npm":
        if subcommand == "ci":
            return None if {"--ignore-scripts", "--ignore-scripts=true"} & set(flags) else "W1"
        return "E1" if subcommand in ("install", "i") and len(positionals) == 1 else None
    if tool == "yarn":
        if subcommand is None:
            if {"-v", "--version", "-h", "--help"} & set(flags) or not YARN_PREFIX.search(prefix):
                return None
        elif subcommand != "install":
            return None
        return None if frozen or {"--immutable", "--immutable=true"} & set(flags) else "E2"
    if subcommand not in ("install", "i"):
        return None
    if tool == "pnpm":
        return None if frozen and "--no-frozen-lockfile" not in flags else "E3"
    return None if frozen else "E4"


def commands(line):
    """Yield (offset, rule) for each offending command in one logical line."""
    line = ECHO.sub(lambda m: " " * len(m[0]), line)
    # Blank the array syntax and keep the offsets.
    line = EXEC_FORM.sub(lambda m: re.sub(r"""[\[\]",]""", " ", m[0]), line)

    # A quoted argument is one word of its command: hide its spaces and separators behind NUL.
    # A quoted command is scanned on its own.
    nested = []

    def hide(match):
        text, quoted = match.string, match[0]
        if COMMAND_STRING.search(text[:match.start()]) or (
                quoted[0] == '"' and ("$(" in quoted or "`" in quoted)):
            inner = quoted[1:-1].replace('\\"', ' "')
            nested.extend((match.start() + 1 + offset, rule) for offset, rule in commands(inner))
            return "\0" * len(quoted)
        return re.sub(r"""[\s;|&"'`()]""", "\0", quoted)

    line = QUOTED.sub(hide, line)
    # After `hide`: a quoted redirect target is one word here.
    line = REDIRECT.sub(lambda m: " " * len(m[0]), line)
    yield from nested
    start = 0
    for separator in [*SEPARATOR.finditer(line), None]:
        end = separator.start() if separator else len(line)
        tokens = list(re.finditer(r"\S+", line[start:end]))
        for index, token in enumerate(tokens):
            tool = TOOL.fullmatch(token[0].strip("\0"))
            if not tool:
                continue
            args = [t[0].replace("\0", "") for t in tokens[index + 1:]]
            offset = start + token.start()
            rule = classify(tool[1], args, line[:offset])
            if rule:
                yield offset, rule
            break
        if separator:
            start = separator.end()


def logical_lines(lines, is_yaml):
    """Join `\\` continuations. Yield (text, [(offset, line number), ...])."""
    text, starts = "", []
    folded = base = None  # key column and content indent of the open `>` scalar
    for number, raw in enumerate(lines, 1):
        stripped = raw.lstrip()
        if stripped.startswith(("#", "@#")) or (is_yaml and YAML_LABEL.match(raw)):
            continue
        part = QUOTED_OR_COMMENT.sub(lambda m: "" if m[1] else m[0], raw).rstrip()
        starts.append((len(text), number))
        indent = len(raw) - len(stripped)
        if folded is not None and stripped and indent <= folded:
            folded = None
        if folded is not None and base is None and stripped and indent > folded:
            base = indent
        if part.endswith("\\"):
            text += part[:-1] + " "
            continue
        if is_yaml and (header := FOLDED.match(part)):
            folded, base = len(header[1]), None
        elif folded is not None and indent == base and stripped and number < len(lines):
            following = lines[number].lstrip()
            if following and len(lines[number]) - len(following) == base:
                text += part + " "
                continue
        yield text + part, starts
        text, starts = "", []
    if starts:
        yield text, starts


def scan_file(path, is_yaml):
    """Yield (line number, rule, allow reason or None) for one command file."""
    with open(path, encoding="utf-8", errors="replace") as handle:
        lines = handle.read().split("\n")
    for text, starts in logical_lines(lines, is_yaml):
        for offset, rule in commands(text):
            number = starts[bisect.bisect_right(starts, (offset, len(lines) + 1)) - 1][1]
            allow = ALLOW_COMMENT.search(lines[number - 1])
            if not allow and number > 1 and lines[number - 2].lstrip().startswith(("#", "@#")):
                allow = ALLOW_COMMENT.search(lines[number - 2])
            yield number, rule, allow[1] if allow else None


def is_command_file(relative):
    parts = relative.split("/")
    patterns = COMMAND_FILES + GITHUB_FILES if parts[0] == ".github" else COMMAND_FILES
    return any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in patterns)


def inside(path, root):
    """False for a symlink that points out of the root."""
    return not os.path.islink(path) or os.path.realpath(path).startswith(os.path.join(root, ""))


def read_allow_file(root):
    path = os.path.join(root, ALLOW_FILE)
    if not os.path.isfile(path) or not inside(path, root):
        return []
    with open(path, encoding="utf-8", errors="replace") as handle:
        entries = (re.fullmatch(r"\s*([^#\s][^#]*?)\s+#\s*(\S.*?)\s*", line.rstrip("\n"))
                   for line in handle)
        return [(entry[1], entry[2]) for entry in entries if entry]


def lint(root):
    """Return (findings, number of files scanned). A finding is (path, line, rule, reason)."""
    root = os.path.realpath(root)
    allowed_files = read_allow_file(root)
    findings, scanned, locked_dirs = [], 0, set()

    def add(relative, line, rule, reason):
        if reason is None:
            reason = next((why for glob, why in allowed_files
                           if fnmatch.fnmatchcase(relative, glob)), None)
        findings.append((relative, line, rule, reason))

    # Top-down, so a parent directory is always seen before its children.
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(d for d in subdirs if d not in SKIP_DIRS)
        if LOCKFILES.intersection(files) or os.path.dirname(directory) in locked_dirs:
            locked_dirs.add(directory)
        for name in sorted(files):
            path = os.path.join(directory, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            if name == "package.json":
                scanned += 1
                if directory not in locked_dirs:
                    add(relative, 1, "E5", None)
            elif is_command_file(relative) and os.path.isfile(path) and inside(path, root):
                scanned += 1
                for line, rule, reason in scan_file(path, name.endswith((".yml", ".yaml"))):
                    add(relative, line, rule, reason)
    return findings, scanned


def escape(value, is_property=False):
    """Escape a workflow command value: paths and reasons come from the PR author."""
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return value.replace(":", "%3A").replace(",", "%2C") if is_property else value


def cell(value):
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace("|", "\\|")
    return value.replace("\r", " ").replace("\n", " ")


def write_summary(path, findings, total):
    with open(path, "a", encoding="utf-8", errors="backslashreplace") as handle:
        handle.write(f"### lockfile-lint\n\n{total}\n\n")
        if findings:
            handle.write("| Level | Rule | File | Line | Detail |\n|---|---|---|---|---|\n")
        for relative, line, rule, reason in findings:
            level = MESSAGES[rule][0] if reason is None else "allowed"
            detail = MESSAGES[rule][1] if reason is None else reason
            handle.write(f"| {level} | {rule} | {cell(relative)} | {line} | {cell(detail)} |\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="directory to check (default: .)")
    parser.add_argument("--warn-only", action="store_true", help="always exit 0")
    args = parser.parse_args(argv)
    if not os.path.isdir(args.root):
        parser.error(f"--root is not a directory: {args.root}")
    # A file name that is not valid UTF-8 must not crash the report.
    sys.stdout.reconfigure(errors="backslashreplace")

    findings, scanned = lint(args.root)
    errors = warnings = allowed = 0
    for relative, line, rule, reason in findings:
        level, message = MESSAGES[rule]
        if reason is not None:
            level, message = "notice", f"allowed: {reason}"
            allowed += 1
        elif level == "error":
            errors += 1
        else:
            warnings += 1
        print(f"::{level} file={escape(relative, True)},line={line},"
              f"title=lockfile-lint {rule}::{escape(message)}")

    total = (f"lockfile-lint: {errors} errors, {warnings} warnings, {allowed} allowed, "
             f"{scanned} files scanned")
    print(total)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        write_summary(os.environ["GITHUB_STEP_SUMMARY"], findings, total)
    return 1 if errors and not args.warn_only else 0


if __name__ == "__main__":
    sys.exit(main())
