# Secrets (scan gate and allowlist)

Nothing secret is committed to this repository — not to a feature branch, not "temporarily", not in a test.
`.env*` files are gitignored — the `.example`, `.sample` and `.template` templates excepted — so a broad
`git add` cannot stage one. Credentials of the card-scan services live in the deployment environment that
reads them, never in a file here.

## Running the scan

```bash
gitleaks dir . --redact --no-banner; echo exit=$?   # 0 == clean
```

`--redact` keeps the matched value out of your terminal and out of CI logs. The scan is only a gate while it
stays clean: a new real secret must be finding number one, not number 190. Do not "fix" a red scan by
widening the allowlist.

## What the allowlist covers

[../.gitleaks.toml](../.gitleaks.toml) extends the default rules (`[extend] useDefault = true`) and allowlists
nothing: this tree scans clean with the default rules, so no entry is needed yet. No rule is disabled.

## Adding an entry

One entry per reason, with a `description` that states why the string is public or test-only.

- Anchor on the **identifier**, never on the value. A regex of the value, or of a value prefix, is a secret
  scanner that no longer detects that secret.
- Prefer `regexTarget = "line"` over `paths`. gitleaks evaluates `paths` and `regexes` of one entry with
  **OR**, so an entry that lists a path allowlists every rule over that whole file — a real secret committed
  there is then invisible. Keep `paths` for data/asset files that cannot hold a credential.
- For a fixture inside a test, anchor on the test helper or the constant name so the rest of the file stays
  scanned.
- Never allowlist a directory of source, a whole tree, or a rule.
- Re-run the full scan afterwards and check that removing the new entry brings back exactly the findings it
  is meant to cover.

An agent never changes the allowlist. Only the owner ships such a commit, in its own pull request:
`secret-gate` fails on every change to `.gitleaks.toml` by design, and no trailer, label or variable turns it
green.

## The scan in CI

`.github/workflows/secrets-ci.yml` runs one job, `secret-gate`, on every pull request and every push to
`main`. It installs gitleaks 8.30.1 from the release archive, checks its sha256, and runs
`scripts/ci-secret-scan.sh --base <base>` and then `scripts/ci-secret-scan.test.sh`. The scan has three steps,
all run:

1. range scan: gitleaks over every commit of `<base>..<head>`, so a secret that was added and removed again
   inside the range is still found;
2. tree scan: gitleaks over an export of the tracked files of HEAD (`git archive HEAD` unpacked into a
   temporary directory, scanned with this repository's `.gitleaks.toml`), so the untracked build output of a
   development host is not scanned;
3. allowlist guard: fails on any change to `.gitleaks.toml` in the range, on a `.gitleaksignore` file, and on
   an added inline allow comment.

`secret-gate` is meant to become a required check on `main`.

## When the scan finds something

A finding on new or changed content is treated as a live secret.

1. Do not commit, and do not allowlist it.
2. Remove it from the file — including from history if it was already committed (`git commit --amend` on an
   unpushed commit; a pushed commit means the value is public).
3. If the value ever reached a remote, rotate it and consider the old one burned; a redacted scan log does not
   un-publish it.
4. Tell the owner of the credential (and the person who wrote it) what was exposed, where, and that it has
   been rotated.
5. Keep the value in the deployment environment only, then confirm `gitleaks dir . --redact --no-banner`
   exits 0.
