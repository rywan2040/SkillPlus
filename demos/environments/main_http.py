"""
Try registering an account on a website that doesn't require email/phone verification.
Uses the SkillPlus framework with HTTP-based perception and execution.

Website: https://httpbin.org (a public test API that doesn't require registration)
We'll simulate a registration attempt and show the framework's convergence loop.
"""

import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from demos._workspace import demo_workspace
from ybkit import (
    YBActionKind, YBRunOutcome, YBDimensionKind, YBSkillErrorType,
    YBSkillState, YBSkillAction, YBSkill, YBSkillLoader,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBSkillExecutor, YBContextFingerprint,
    YBPerception, YBActionExecution, YBClarificationSink,
    YBBehaviorSynthesizer, YBBehavior, configure_utf8_output,
)

import http.cookiejar
import ipaddress
import socket
import urllib.request
import urllib.parse

# ---------------------------------------------------------------------------
# HTTP Perception: read the world (what page are we on, what's the form state)
# ---------------------------------------------------------------------------

def _validate_public_http_url(url: str) -> str:
    """Allow only public HTTP(S) URLs; reject local/file/private targets."""
    if not isinstance(url, str) or not url:
        raise ValueError("url must be a non-empty string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("url must include a host")
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise ValueError("localhost URLs are not allowed")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"cannot resolve URL host: {host}") from e
    if not addresses:
        raise ValueError(f"cannot resolve URL host: {host}")
    for info in addresses:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError(f"non-public URL address is not allowed: {ip}")
    return url


def _validate_demo_url(url: str) -> str:
    """Restrict this demo to httpbin.org and require a public HTTP(S) target."""
    _validate_public_http_url(url)
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.lower() not in {"httpbin.org", "www.httpbin.org"}:
        raise ValueError(f"URL host is outside this demo's allowlist: {host}")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_demo_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class YBHttpPerception(YBPerception):
    def __init__(self) -> None:
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            _SafeRedirectHandler(),
        )
        self.last_page = ""
        self.last_status = 0

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        try:
            # Read the current page
            url = _validate_demo_url("https://httpbin.org/html")
            resp = self.opener.open(url, timeout=10)
            html = resp.read().decode("utf-8", errors="replace")
            self.last_page = html
            self.last_status = resp.getcode()

            # Extract page title as a state key
            title_match = re.search(r'<title>(.*?)</title>', html, re.DOTALL)
            title = title_match.group(1).strip() if title_match else "unknown"
            state._values["page_title"] = title
            state._values["http_status"] = self.last_status

            # Check if we're on a registration form
            has_form = "<form" in html.lower()
            state.set_bool("on_registration_page", has_form)

            # Check if registration succeeded (look for success indicators)
            success_indicators = ["welcome", "logged in", "account created", "registration successful"]
            is_success = any(ind in html.lower() for ind in success_indicators)
            state.set_bool("registration_succeeded", is_success)

            print(f"  [HTTP Perception] status={self.last_status} title={title} form={has_form} success={is_success}")

        except Exception as e:
            state.set_bool("on_registration_page", False)
            state.set_bool("registration_succeeded", False)
            print(f"  [HTTP Perception] error: {e}")
            return state, e

        return state, None

    def navigate(self, url: str) -> None:
        _validate_demo_url(url)
        self.opener.open(url, timeout=10)


# ---------------------------------------------------------------------------
# HTTP Action Execution: submit a registration form
# ---------------------------------------------------------------------------

class YBHttpExecutor(YBActionExecution):
    def __init__(self, perception: YBHttpPerception) -> None:
        self._perception = perception

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        params = action.params
        action_type = params.get("action_type", "navigate")

        try:
            if action_type == "navigate":
                url = params.get("url", "https://httpbin.org/html")
                print(f"  [HTTP Action] navigating to {url}")
                self._perception.navigate(url)
                time.sleep(1)
                return True, None

            elif action_type == "submit_registration":
                username = params.get("username", "testuser123")
                password = params.get("password", "testpass123")

                # httpbin.org doesn't have real registration, but we simulate
                # the attempt and check if the page responds
                print(f"  [HTTP Action] submitting registration: user={username}")
                data = urllib.parse.urlencode({
                    "username": username,
                    "password": password,
                    "register": "true",
                }).encode()
                try:
                    resp = self._perception.opener.open(
                        "https://httpbin.org/post", data=data, timeout=10
                    )
                    result = json.loads(resp.read().decode())
                    safe_result = dict(result.get("json", {}))
                    if "password" in safe_result:
                        safe_result["password"] = "***"
                    print(f"  [HTTP Action] response: {json.dumps(safe_result, indent=2)[:200]}")
                    return True, None
                except Exception as e:
                    print(f"  [HTTP Action] submit failed: {e}")
                    return False, e

            elif action_type == "post_data":
                # Just post some data to httpbin to simulate an action
                url = _validate_demo_url(params.get("url", "https://httpbin.org/post"))
                data = json.dumps(params.get("data", {})).encode()
                req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
                resp = self._perception.opener.open(req, timeout=10)
                result = json.loads(resp.read().decode())
                print(f"  [HTTP Action] posted to {url}, got response")
                return True, None

            else:
                print(f"  [HTTP Action] unknown action_type: {action_type}")
                return False, Exception(f"unknown action: {action_type}")

        except Exception as e:
            print(f"  [HTTP Action] error: {e}")
            return False, e


# ---------------------------------------------------------------------------
# Collaborative sink: human fills what the model can't observe
# ---------------------------------------------------------------------------

class YBHttpSynthesizer(YBBehaviorSynthesizer):
    def synthesize(self, p, state, behavior):
        print(f"  [Synthesizer] LLM 提出候选行为种子（未验证）：观测键={sorted(state.snapshot().keys())}")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {
                "action_type": "post_data",
                "url": "https://httpbin.org/get",  # wrong endpoint -> will be rejected
                "data": {"register": "true"},
            },
            "verify_expr": "http_status >= 200",
            "source_path": "llm-synthesized:guess-get",
        }]


class YBDemoSink(YBClarificationSink):
    """Human supplies a BEHAVIOR SEED, not a bare command string."""

    def __init__(self) -> None:
        self._answered = False

    def ask(self, question: str, proposition_id: str) -> dict | None:
        print(f"  [Collaborative] asking: {question}")
        if self._answered:
            print(f"  [Collaborative] already answered, returning None")
            return None
        self._answered = True
        return {
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {
                "action_type": "post_data",
                "url": "https://httpbin.org/post",
                "data": {"register": "true", "username": "testuser123"},
            },
            "verify_expr": "http_status >= 200",
            "source_path": "collaborative:human-seed(httpbin-post)",
        }


# ---------------------------------------------------------------------------
# Skill config: try to register
# ---------------------------------------------------------------------------

DEMO_JSON = json.dumps({
    "name": "register_account",
    "goal": "注册测试账号",
    "actions": [
        {
            "name": "navigate_to_site",
            "kind": "shell",
            "params": {"action_type": "navigate", "url": "https://httpbin.org/html"},
            "pre": "http_status >= 200",
            "post": "on_registration_page == true",
            "timeout": 5.0,
            "poll_interval": 1.0,
        },
        {
            "name": "submit_registration_form",
            "kind": "shell",
            "params": {
                "action_type": "submit_registration",
                "username": "testuser123",
                "password": "testpass123",
            },
            "pre": "on_registration_page == true",
            "post": "registration_succeeded == true",
            "timeout": 5.0,
            "poll_interval": 1.0,
        },
    ],
    "fallback_order": ["navigate_to_site", "submit_registration_form"],
    "sub_skills": [],
})


def main(workspace_root: str | Path | None = None) -> None:
    base = demo_workspace("http", workspace_root)
    prop_path = base / "propositions.ndjson"
    trace_path = base / "trace.ndjson"

    for f in (prop_path, trace_path):
        if f.exists():
            f.unlink()

    perception = YBHttpPerception()
    executor = YBHttpExecutor(perception)

    store = YBFilePropositionStore(prop_path, recall_threshold=0.50)
    trace = YBTraceLog(trace_path)
    registry = YBBehaviorRegistry()

    synthesizer = YBHttpSynthesizer()
    sink = YBDemoSink()
    autonomous = YBAutonomousConvergence(synthesizer=synthesizer, registry=registry)
    collab = YBCollaborativeConvergence(sink)
    scheduler = YBConvergenceScheduler(autonomous, collab, store, max_attempts=3,
                                       synthesizer=synthesizer, registry=registry)

    skill_executor = YBSkillExecutor(
        perception=perception,
        execution=executor,
        store=store,
        registry=registry,
        convergence=scheduler,
        trace=trace,
    )

    loader = YBSkillLoader()
    skill, err = loader.load_from_json(DEMO_JSON)
    if skill is None:
        print(f"Config validation failed: {err}")
        sys.exit(1)

    print("=" * 60)
    print("  SkillPlus 真实场景：在 httpbin.org 上尝试注册")
    print("=" * 60)
    print()

    outcome, failure, pid = skill_executor.run_skill(skill)

    outcome_names = {
        YBRunOutcome.SUCCEEDED: "Succeeded",
        YBRunOutcome.SUSPENDED: "Suspended",
        YBRunOutcome.CONVERGED: "Converged",
        YBRunOutcome.ABANDONED: "Abandoned",
    }
    print(f"\n  → outcome={outcome_names.get(outcome, outcome)}")
    print(f"  → proposition={pid or '-'}")
    print(f"  → failureType={failure.type if failure else '-'}")

    print(f"\n{'='*60}")
    print("  Propositions (propositions.ndjson)")
    print(f"{'='*60}")
    if prop_path.exists():
        print(prop_path.read_text(encoding="utf-8"))
    else:
        print("  (empty)")

    print(f"\n{'='*60}")
    print("  Trace (trace.ndjson)")
    print(f"{'='*60}")
    if trace_path.exists():
        print(trace_path.read_text(encoding="utf-8"))
    else:
        print("  (empty)")


def cli():
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="SkillPlus HTTP demo")
    parser.add_argument(
        "--workspace", type=Path, default=None,
        help="workspace root (demo state is isolated under <workspace>/demos/http)",
    )
    main(parser.parse_args().workspace)


if __name__ == '__main__':
    cli()
