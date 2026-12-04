# splitbill

Split a restaurant bill between friends, with tip. `cfl try` made this repo for you, to try
[code-factory](https://github.com/gilad201/code-factory) on something small: it has a real bug and a
couple of missing features.

```sh
uv run splitbill 100 3 --tip 15
```

## More to hand the factory

```sh
cfl add --project try "add a --json flag to the splitbill CLI that prints the shares as a JSON list of amounts"
cfl add --project try "add a --names option to the splitbill CLI that labels each share with a name"
```

When you're done: delete this repo on GitHub, `~/.code-factory/try/`, and the `[projects.try]` table in
`~/.code-factory/config.toml`.
