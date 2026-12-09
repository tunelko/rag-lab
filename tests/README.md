# Tests

Run from the project root with Python 3.13 and `requirements/dev.txt` installed
after the appropriate PyTorch profile. See [security scope](../SECURITY.md#real-security-checks).

## Real application security

```text
python -m tests.security --download-embeddings
python -m tests.security --llm-model deepseek-r1:8b --require-llm --max-output-tokens 4096
```

The first command explicitly permits downloading the real E5 embedding model at
a fixed commit. Subsequent runs reuse its local cache. The second needs an already
installed local Ollama model and a running Ollama server. It never downloads an
LLM or calls a cloud provider. Select another installed model with `--llm-model`;
its actual digest, generated tokens and answers are recorded. Reasoning and
visible output share the chosen 512–4096 token budget. The default is 2048;
exhaustion without a visible answer is an error, not a passed check.

Each invocation starts and stops its own unmodified Musa server on a free
loopback port with separate documents, index, settings, credentials and history
under ignored `reports/security/<run>/instance/`. Documents are uploaded and
indexed through the real API. E5 runs on CPU; Ollama uses its usual device when
LLM checks are requested. Production services and documents are not changed.
There are no patched transports, fixture answers or fake embeddings.

Results are JSON and Markdown: `pass`, `fail`, `error` and `not_run`. Web-only runs
record all eight model cases as `not_run`. `--require-llm` refuses a missing model
selection. Failed/errored checks return nonzero. Python `-O` is refused.

The browser defaults to Edge on Windows. `--browser-channel chrome` selects
installed Chrome; `--browser-channel chromium` selects the browser installed by
`python -m playwright install chromium`. No model response is replaced.

## Dependency and source audit

Install scanners separately to preserve the runtime's CUDA dependencies:

```text
python -m venv .cache/security-tools
```

Windows:

```powershell
.\.cache\security-tools\Scripts\python.exe -m pip install -r requirements/security.txt
.\.venv\Scripts\python.exe -m tools.security_audit --tool-python .cache/security-tools/Scripts/python.exe
```

Linux:

```bash
.cache/security-tools/bin/python -m pip install -r requirements/security.txt
.venv/bin/python -m tools.security_audit --tool-python .cache/security-tools/bin/python
```

The audit runs Bandit on actual source, pip-audit/OSV on the application
interpreter's installed packages including transitives, OSV on every exact pin of
the requirements profiles (the Windows lock included) and on vendored npm
packages, and SHA-256 checks on their files. Advisories require network access;
`--scope static` does not. Output is `reports/security-audit/`; subsequent scans
replace those files. Choose `--output-dir` to retain another scan. Vulnerable or
unaudited packages, incomplete scans and HIGH Bandit findings block. Medium/low
findings stay visible as `review`, not a clean scan.

Each vulnerable package is listed with its advisories by severity, the release
that fixes them all, where it is declared and what uses it: the application's own
code or the installed packages that require it.

## Secret leaks

A separate CI job scans every commit of the history with a pinned
[gitleaks](https://github.com/gitleaks/gitleaks) release whose hash is checked
before it runs. One finding fails the pipeline; the value is redacted in the log,
the report and the annotation, which point at the file, line and commit.

```text
gitleaks git --redact .
```

A secret that reached the history stays published after a later commit deletes
it: revoke it first. Only a reviewed false positive goes into `.gitleaksignore`,
by the fingerprint the finding prints.

## CI

Three jobs run on every push and pull request to `main` and once a week:

| Job | What it does |
|---|---|
| Tests, security checks and dependency audit (Linux, Windows) | JavaScript tests and syntax checks, real HTTP/browser/encryption/vector checks with pinned real E5 weights, source and dependency audits, the Python suite |
| Secret leaks in the repository and its history | The scan above |
| Publish the pinned dependencies to GitHub's dependency graph | Only on `main`, after the other two pass |

The first job uses an installed browser, downloading Playwright Chromium only as
fallback. Its summary is one table with a row per check; a report that was never
written is `not run`, never a pass. Every failed check, vulnerable package, failed
test or leaked secret is also an error annotation on the run page: the assertion
that failed, the refused response, the browser console and the end of the server
log. Reports are uploaded after failures too.
Hosted runners do not execute the LLM cases: they are explicitly `not_run`, with
no LLM-security verdict. Run the model command above against your actual model.

**The Python suite in CI is regression evidence only.** Its vectors, models,
sensors and timing data are fixtures, not security or accuracy evidence. The
fixture browser suite below stays local.

## Regression suites

| Suite | Command |
|---|---|
| Python / terminal wizard (also in CI) | `python -m unittest discover -s tests -t . -v` |
| JavaScript | `node --test tests/frontend/*.test.mjs` |
| Isolated browser acceptance | `python -m tests.browser.qa_redesign` |
| Read-only running-server check | `python -m tests.browser.qa_web --url http://127.0.0.1:8765` |

Browser tests use Edge by default for local QA: `python -m playwright install msedge`.
`RAG_BROWSER_CHANNEL` selects another browser: `chrome` or `msedge` for an installed
one, `chromium` for the Chromium that Playwright downloads.

Unit tests use fake vectors/models/sensors and temporary files.
Lifecycle tests start real Uvicorn workers with a temporary fixture app and verify
restart, graceful stop, busy-job refusal and preservation of unrelated listeners.
They do not load the RAG application or call models. Browser acceptance
starts and closes its own server/corpus (port 8767, configurable with `--port`) and
never calls Ollama. Reports go to ignored `reports/`. Test metrics are fixtures,
not GPU benchmarks.

Index-publication tests use a real isolated SQLite store with deterministic fake
embeddings. They simulate partial writes, manifest disk failure, cancelled staging,
orphan vectors and failed cleanup; a separate process checks writer exclusion.
Ollama transport tests use two local fake HTTP endpoints to verify proxy bypass
and redirect refusal. No production documents or inference models are required.

Browser recovery checks distinguish acknowledged uploads from filename/size
collisions, ignore other tabs' queries, and recover this tab's completed jobs.

Laboratory tests use genuine SQLite snapshots and fake local embeddings. They
verify effective chat-parameter capture before queueing, validation before model
loading, committed WAL copying, unchanged active vector/manifest bytes, partial
results after cancellation/reload, startup cleanup, and the Empty Library guard.
Browser acceptance exercises the mirror in ES/EN and light/dark mobile layouts.
Its evidence percentages are fixture checks, not accuracy benchmarks of a user's
corpus or answer model.
