# CI Troubleshooting Quick Reference

Common CI failure patterns and how to diagnose them from the logs.

## Reading CI Logs

```bash
# With gh
gh run view <RUN_ID> --log-failed

# With curl — download and extract
curl -sL -H "Authorization: token $GITHUB_TOKEN" \
  https://api.github.com/repos/$GH_OWNER/$GH_REPO/actions/runs/<RUN_ID>/logs \
  -o ~/.hermes/cache/scratch/ci-logs.zip && unzip -o ~/.hermes/cache/scratch/ci-logs.zip -d ~/.hermes/cache/scratch/ci-logs
```

## Common Failure Patterns

### Test Failures

**Signatures in logs:**

```text
FAILED tests/test_foo.py::test_bar - AssertionError
E       assert 42 == 43
ERROR tests/test_foo.py - ModuleNotFoundError
```

**Diagnosis:**

1. Find the test file and line number in the traceback
2. `read_file` the failing test
3. Check if it is a logic error or a stale test assertion
4. Check for missing dependencies in CI

**Common fixes:**

- Update assertion to match expected behavior
- Add missing dependency to requirements.txt / pyproject.toml
- Fix flaky test: add retry, mock external service, fix race condition

### Lint / Format Failures

**Signatures in logs:**

```text
src/auth.py:45:1: E302 expected 2 blank lines, found 1
src/auth.py:46:81: E501 line too long (95 > 88 characters)
error: would reformat src/auth.py
```

**Diagnosis:**

1. Parse `file:line:col` from output
2. Read the referenced file
3. Check the project's actual formatter/linter config

**Common fixes:**

- Run the formatter: `black .`, `ruff format .`, `isort .`
- Fix the specific style issue
- Add narrow ignores only when justified

### Type Check Failures (mypy / pyright)

**Signatures in logs:**

```text
src/auth.py:45: error: Incompatible return value type
src/auth.py:46: error: Function is missing a return type annotation
```

**Diagnosis:**

1. Read the file and function
2. Check the declared interface
3. Compare with the caller's expectation

**Common fixes:**

- Fix the type at the source
- Add a precise annotation
- Use `# type: ignore` only as a last resort with a comment

### Build / Compilation Failures

**Signatures in logs:**

```text
ModuleNotFoundError: No module named 'some_module'
npm ERR! 404 package not found
```

**Diagnosis:**

1. Check the CI language/runtime version
2. Compare local and CI dependency manifests
3. Look for platform-specific dependencies

**Common fixes:**

- Add the missing dependency
- Pin compatible versions
- Update the build image

### Permission / Auth Failures

**Signatures in logs:**

```text
fatal: could not read Username for 'https://github.com': No such device or tty
Error: Resource not accessible by integration
403 Forbidden
```

**Diagnosis:**

1. Check the workflow's `permissions` block
2. Verify token scopes and secret names
3. Check fork PR restrictions

**Common fixes:**

- Add the minimum required `permissions`
- Correct the token scope
- Use a trusted workflow path

### Timeout Failures

**Signatures in logs:**

```text
Error: The operation was canceled.
The job running on runner ... has exceeded the maximum execution time
```

**Diagnosis:**

1. Check which step timed out
2. Look for infinite loops or hung processes
3. Check for slow network calls

**Common fixes:**

- Add `timeout-minutes` to the step
- Fix the underlying performance issue
- Split parallel work

### Docker / Container Failures

**Signatures in logs:**

```text
docker: Error response from daemon
failed to solve: failed to compute cache key
COPY failed: file not found
```

**Diagnosis:**

1. Check the Dockerfile and build context
2. Verify paths and `.dockerignore`
3. Check base-image availability

**Common fixes:**

- Correct the path
- Update `.dockerignore`
- Pin or mirror the base image

## Auto-Fix Decision Tree

```text
CI Failed
├── Test failure
│   ├── Assertion mismatch → update test or fix logic
│   └── Import/module error → add dependency
├── Lint failure → run formatter, fix style
├── Type error → fix types
├── Build failure
│   ├── Missing dep → add dependency
│   └── Version conflict → update pins
├── Permission error → update workflow permissions (needs user)
└── Timeout → investigate perf (may need user input)
```

## Re-running After Fix

```bash
git add <fixed_files> && git commit -m "fix: resolve CI failure" && git push

# Then monitor
gh pr checks --watch 2>/dev/null || \
  echo "Poll with: curl -sL -H \"Authorization: token ***\" https://api.github.com/repos/.../commits/$(git rev-parse HEAD)/status"
```
