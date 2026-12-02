"""Modal sandbox runner — executes evals in isolated cloud containers.

Each sandbox gets its own filesystem, so CLI auth state doesn't conflict
between parallel runs. The actual runner code (ClaudeRunner, etc.) runs
unchanged inside the sandbox via entry.py.
"""

import json
import os
import time
from pathlib import Path

import modal

from evals.remote.sandbox_env import claude_code_package, sandbox_passthrough_env

# Name of the Modal secret mounted into each sandbox. Override with env var
# to use a different secret name without patching the source.
SECRET_NAME = os.environ.get("CULTIVAR_MODAL_SECRET", "eval-sandbox-secrets")
_MODAL_APP_NAME = os.environ.get("CULTIVAR_MODAL_APP", "cultivar")

EVALS_DIR = Path(__file__).parent.parent

# Image: debian + node + claude/copilot/gemini CLIs + python deps
# Skill-specific CLIs (e.g. `pc`, `gh`, `aws`) belong in the task `setup` field,
# not here — see docs/sandbox.md for the pattern.
eval_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("curl", "git", "jq", "procps")
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
        "apt-get install -y nodejs",
    )
    # Modal caches a layer per distinct command, so each pinned version gets its own image.
    .run_commands(f'npm install -g "{claude_code_package()}" @google/gemini-cli @github/copilot')
    .pip_install("pyyaml")
    .add_local_dir(str(EVALS_DIR / "runners"), remote_path="/workspace/evals/runners")
    .add_local_file(str(EVALS_DIR / "remote" / "entry.py"), remote_path="/workspace/evals/remote/entry.py")
)

app = modal.App.lookup(_MODAL_APP_NAME, create_if_missing=True)

# Wall-clock budget the sandbox itself gets, on top of the agent's per-call
# timeout. The buffer covers image cold-start, setup, verify, teardown, and
# workdir extraction — everything the sandbox does outside the agent run.
SANDBOX_BUFFER_S = 60


def run_one_remote(
    runner: str,
    intent: str,
    variant: str,
    max_turns: int = 10,
    skill_dir: str = "",
    setup: str = "",
    teardown: str = "",
    verify: str = "",
    workdir_out: Path | None = None,
    workdir_src: str = "/workspace/app",
    docs_context: str = "",
    timeout: int = 90,
    extra_tools: list[str] | None = None,
    model: str | None = None,
) -> dict:
    """Run a single eval task in a Modal sandbox. Returns the runner result dict."""
    secrets = [modal.Secret.from_name(SECRET_NAME)]
    image = eval_image

    # Bake skill files into the image if needed
    if skill_dir:
        local_skill = Path(skill_dir)
        if not local_skill.exists():
            return {
                "error": "skill_dir_not_found",
                "conversation_md": f"# Error\n\nSkill directory not found: {skill_dir}\n",
            }
        skill_name = local_skill.name
        image = image.add_local_dir(
            str(local_skill),
            remote_path=f"/workspace/.claude/skills/{skill_name}",
        )
        # Remote skill_dir is the path inside the sandbox
        skill_dir = f"/workspace/.claude/skills/{skill_name}"

    t_start = time.time()
    sb = modal.Sandbox.create(
        app=app,
        image=image,
        timeout=timeout + SANDBOX_BUFFER_S,
        secrets=secrets,
        workdir="/workspace",
    )
    t_sandbox = time.time()

    def exec_with_passthrough(*args: str):
        # Read per exec, not at create: the image build and setup can outlast a
        # short-lived CI identity token, and a refreshed token file reaches each command.
        passthrough = sandbox_passthrough_env()
        extra = [modal.Secret.from_dict({**passthrough})] if passthrough else None
        return sb.exec(*args, secrets=extra)

    try:
        # Run setup command inside sandbox
        if setup:
            p = exec_with_passthrough("bash", "-c", setup)
            p.stdout.read()  # drain pipe so wait() doesn't block
            setup_stderr = p.stderr.read()
            p.wait()
            if p.returncode != 0:
                return {
                    "error": f"setup_failed (exit {p.returncode})",
                    "stderr": setup_stderr[:2000],
                    "conversation_md": f"# Error\n\nSetup command failed (exit {p.returncode})\n```\n$ {setup}\n{setup_stderr[:1000]}\n```\n",
                }
        t_setup = time.time()

        # Drop the with-docs prompt prefix as a file in the sandbox so we can
        # pass it to entry.py without bloating argv (~100 KB cap, but argv is
        # noisy and harder to inspect than a file the entry script reads).
        docs_file_remote = ""
        if docs_context:
            docs_file_remote = "/workspace/.docs_context.txt"
            sb.filesystem.write_text(docs_context, docs_file_remote)

        # Run the eval via entry.py
        cmd_args = [
            "python3",
            "/workspace/evals/remote/entry.py",
            "--runner",
            runner,
            "--intent",
            intent,
            "--variant",
            variant,
            "--max-turns",
            str(max_turns),
            "--skill-dir",
            skill_dir,
            "--cwd",
            workdir_src,
            "--timeout",
            str(timeout),
        ]
        if docs_file_remote:
            cmd_args.extend(["--docs-file", docs_file_remote])
        if extra_tools:
            cmd_args.extend(["--extra-tools", ",".join(extra_tools)])
        if model:
            cmd_args.extend(["--model", model])
        p = exec_with_passthrough(*cmd_args)
        stdout = p.stdout.read()
        stderr = p.stderr.read()
        p.wait()
        t_eval = time.time()

        if p.returncode != 0:
            return {
                "error": f"sandbox_exit_{p.returncode}",
                "stderr": stderr[:2000],
                "conversation_md": f"# Error\n\nSandbox exited with code {p.returncode}\n```\n{stderr[:1000]}\n```\n",
            }

        try:
            result = json.loads(stdout)
        except json.JSONDecodeError:
            return {
                "error": "invalid_json_from_sandbox",
                "stderr": stderr[:2000],
                "conversation_md": f"# Error\n\nSandbox returned invalid JSON\n```\n{stdout[:1000]}\n```\n",
            }

        # Run verify inside sandbox, from the same dir the agent wrote files
        # into (the sandbox's own default workdir is /workspace, not workdir_src)
        if verify:
            p = exec_with_passthrough("bash", "-c", f"cd {workdir_src} && {verify}")
            verify_stdout = p.stdout.read()
            verify_stderr = p.stderr.read()
            p.wait()
            result["verify_output"] = verify_stdout.strip()
            result["verify_exit_code"] = p.returncode
            if verify_stderr.strip():
                result["verify_stderr"] = verify_stderr.strip()

        # Pull agent-written files out of the sandbox before teardown runs
        if workdir_out is not None:
            p = sb.exec("find", workdir_src, "-type", "f")
            find_stdout = p.stdout.read()
            p.wait()
            files = [line for line in find_stdout.strip().splitlines() if line]
            for abs_path in files:
                rel = Path(abs_path).relative_to(workdir_src)
                # Skip noise dirs — matches the local ignore list
                if any(part in {"__pycache__", ".venv", "node_modules", ".git"} for part in rel.parts):
                    continue
                dest = workdir_out / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                # Keep the local write on our side instead of using
                # copy_to_local, whose signature has drifted across Modal
                # versions. If this capture breaks, code-gen runs autofail
                # silently: the agent writes its file and nothing collects it.
                dest.write_bytes(sb.filesystem.read_bytes(abs_path))

        # Run teardown inside sandbox
        if teardown:
            p = exec_with_passthrough("bash", "-c", teardown)
            p.stdout.read()
            p.wait()
        t_teardown = time.time()

        result["sandbox_timing"] = {
            "create_s": round(t_sandbox - t_start, 1),
            "setup_s": round(t_setup - t_sandbox, 1),
            "eval_s": round(t_eval - t_setup, 1),
            "teardown_s": round(t_teardown - t_eval, 1),
            "total_s": round(t_teardown - t_start, 1),
        }
        return result

    finally:
        sb.terminate()
