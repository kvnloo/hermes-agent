"""A launchd gateway job wrapped in ``/usr/bin/sandbox-exec -f <profile>`` is still this install's gateway.

Studio's ``ai.hermes.gateway`` job runs the installer's osascript-wrapped command inside a seatbelt
profile (``sandbox-exec -f ~/.hermes/profiles/pc/sandbox/agents.sb``). The identity check stripped
only the osascript wrapper, so every client that had to discover the service — every kanban worker
re-attaching while the gateway restarted (11-28 14:10, 11-29 20:50) — was refused
``service_identity_unverified (sandbox-exec is not this install's Python or hermes launcher)``.

``sandbox-exec -f`` only narrows what the inner command may do; it changes no account, home or
program. So exactly that prefix is peeled and the inner command is held to the same rules as before.
Anything else that starts with sandbox-exec (another flag, an inline profile, a relative path, a
look-alike binary, a non-gateway inner command) stays unverified.
"""

from __future__ import annotations

import plistlib

import pytest

from tests.hermes_cli.test_gateway_runtime_service import _launchd_gateway_command

SANDBOX = "/usr/bin/sandbox-exec"


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("case,reason", [
    ("sandboxed_osascript", None),
    ("sandboxed_bare", None),
    ("relative_profile", "service_identity_unverified"),
    ("extra_flag", "service_identity_unverified"),
    ("inline_profile", "service_identity_unverified"),
    ("lookalike_binary", "service_identity_unverified"),
    ("sandboxed_non_gateway", "service_identity_unverified"),
    ("no_inner_command", "service_identity_unverified"),
])
def test_launchd_accepts_the_sandbox_exec_wrapper_only_in_its_exact_form(case, reason, tmp_path, monkeypatch):
    from hermes_cli.gateway_launchd import launchd_program_arguments
    from hermes_cli.gateway_runtime_service_identity import verify_launchd_loaded, verify_launchd_plist
    home = tmp_path / ".hermes"
    command = _launchd_gateway_command(tmp_path, monkeypatch, store=True)
    if case == "sandboxed_non_gateway":
        command = ["/bin/sh", "-c", "id"]
    inner = launchd_program_arguments(command, tmp_path / "logs" / "gateway.log", tmp_path / "logs" / "gateway.error.log")
    if case == "sandboxed_bare":
        inner = command
    profile = str(tmp_path / ".hermes" / "profiles" / "pc" / "sandbox" / "agents.sb")
    argv = {
        "relative_profile": [SANDBOX, "-f", "agents.sb", *inner],
        "extra_flag": [SANDBOX, "-D", "HOME=/tmp", "-f", profile, *inner],
        "inline_profile": [SANDBOX, "-p", "(version 1)(allow default)", *inner],
        "lookalike_binary": [str(tmp_path / "sandbox-exec"), "-f", profile, *inner],
        "no_inner_command": [SANDBOX, "-f", profile],
    }.get(case, [SANDBOX, "-f", profile, *inner])
    env = dict(HERMES_HOME=str(home), HERMES_SUPERVISED_CHILD="1")
    definition = plistlib.loads(plistlib.dumps(dict(Label="ai.hermes.gateway", ProgramArguments=argv,
                                                    EnvironmentVariables=env)))
    output = ("gui/123/ai.hermes.gateway = {\n\tstate = not running\n\tprogram = " + argv[0] + "\n\targuments = {\n"
              + "\n".join("\t\t" + arg for arg in argv) + "\n\t}\n\tenvironment = {\n"
              + "".join(f"\t\t{key} => {value}\n" for key, value in env.items()) + "\t}\n}")
    for verify in (lambda: verify_launchd_plist(definition, "ai.hermes.gateway", home),
                   lambda: verify_launchd_loaded(output, home, uid=123, username="owner")):
        if reason:
            with pytest.raises(ValueError, match=reason):
                verify()
        else:
            verify()
