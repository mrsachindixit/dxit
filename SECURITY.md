# Security Policy

## Security model of `dx`

`dx` is designed to inspect untrusted repositories safely on a developer machine:

- **Local only:** `dx` makes no network requests, sends no telemetry, and requires no accounts.
- **No repository-controlled execution:** nothing read from a repository or from `.dixit/` decides what `dx` executes. Core `dx` never runs a project build or test tool.
- **Strict binary resolution:** external tools (`git`, `javap`, opt-in allow-listed language servers, and `<tool> --version` for the opt-in `dx commands --versions`) are resolved strictly from absolute `PATH` entries (and `JAVA_HOME` / `java.home` for `javap`), never from the repository or current working directory.
- **Read-only `git`:** every `git` invocation passes through one runner (`dxit.common.run_git`) with a runtime-enforced read-only subcommand allow-list (`rev-parse`, `ls-files`, `ls-tree`, `log`, `cat-file`, `config`, and a checked in-repository `diff` used by the hooks), disabled hooks (`core.hooksPath=`), disabled transports (`protocol.allow=never`), and `GIT_NO_LAZY_FETCH=1`.
- **Loopback-only hook server:** `dx hooks serve` binds exclusively to `127.0.0.1`, requires a per-project 48-hex token, checks the `Host` header and `Content-Type`, and reads only inside the repository root.
- **Signed cross-repo links:** `.dixit/links.json` is authenticated with a per-user HMAC-SHA256 key; imported metadata (`dx import`) is validated on every load; indirect links are read-only.
- **Opt-in `--lsp` caveat:** passing `--lsp` explicitly starts an installed allow-listed language server (such as `rust-analyzer` or `jdtls`), which may run project build or workspace-import scripts on its own. Leave `--lsp` off on untrusted repositories.

## Reporting a vulnerability

If you find a security issue — especially any path where untrusted repository content or `.dixit/` data can cause unintended command execution, path traversal, or network access — please report it privately using GitHub Security Advisories:

- https://github.com/mrsachindixit/dxit/security/advisories/new

Please include a minimal reproduction and the output of `dx --version` and your OS/Python version. We aim to acknowledge reports within 72 hours.
