# .github

## lockfile-lint

[`scripts/lockfile_lint.py`](scripts/lockfile_lint.py) checks that every automated install uses the committed lockfile strictly.
It reads `.github/**` YAML and shell files, Dockerfiles, Makefiles, `vercel.json`, `netlify.toml` and every `package.json`.
It runs nothing from the checked repo. Local development (other `*.sh`, `package.json` scripts) is not checked.

| Rule | Level | Finding | Fix |
|---|---|---|---|
| E1 | error | `npm install` / `npm i` with no package | `npm ci` |
| E2 | error | `yarn` / `yarn install` that is not frozen | `yarn install --frozen-lockfile` (Yarn 1), `yarn install --immutable` (Yarn 2+) |
| E3 | error | `pnpm install` / `pnpm i` that is not frozen | `pnpm install --frozen-lockfile` |
| E4 | error | `bun install` / `bun i` that is not frozen | `bun install --frozen-lockfile` or `bun ci` |
| E5 | error | `package.json` with no lockfile in its directory or a parent | create the lockfile and commit it |
| W1 | warning | `npm ci` without `--ignore-scripts` | add the flag if no install script is needed |

Global installs (`-g`) and `npm install <package>` are not findings.

To allow one line, put the comment on that line or on the line before. The reason is required:

```sh
# lockfile-lint: allow <reason>
```

To allow a whole file, add a line to `.lockfile-lint-allow` at the repo root (`*` also matches `/`):

```
examples/*/package.json # <reason>
```

The job summary lists every allow. Run it locally:

```sh
python3 scripts/lockfile_lint.py --root <repo>
```
