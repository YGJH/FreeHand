"""Sub-agent delegation: `freehand delegate` runs one independent headless session for a brief.

The model stays in charge of whether and how to delegate: this is a command reachable from bash, not a new tool.
A child gets a fresh context (its context block plus the brief), its own session and trace, an explicit workdir
or Git worktree, optional model/provider and budgets. Freehand has no sandbox; workdir, worktree and the environment
policy keep mistakes small or scope the usual place work happens, but do not restrict the OS account.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from freehand import gitflow, session
from freehand.runtime import pylaunch, providers
from freehand.workbench import WorkbenchError

DEFAULT_MAX_TURNS = 100
DEFAULT_TIMEOUT_S = 1800.0
USAGE_KEYS = ("model_calls", "tool_calls", "input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens",
              "cost_usd")


def _failure(message: str, *, status: str = "error", exit_code: int = 2, workdir: str = "",
             session_id: str | None = None, model: str | None = None, usage: dict[str, Any] | None = None,
             worktree: dict[str, str] | None = None) -> dict[str, Any]:
    return {"type": "subagent_result", "ok": False, "status": status, "summary": message,
            "session": session_id, "model": model, "usage": usage, "workdir": workdir,
            "worktree": worktree, "exit_code": exit_code}


def _child_command() -> list[str]:
    """This Freehand, launched without importing anything from the child's project folder."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return pylaunch.module_command("freehand")


def _child_env(depth: int) -> dict[str, str]:
    env = pylaunch.child_env(dict(os.environ))
    env.pop("FREEHAND_SESSION", None)        # the child gets its own session; never the parent's path
    env["FREEHAND_SUBAGENT_DEPTH"] = str(depth + 1)
    if not getattr(sys, "frozen", False):
        root = str(Path(__file__).resolve().parents[1])
        parts = [p for p in (env.get("PYTHONPATH") or "").split(os.pathsep) if p]
        if root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([root, *parts])
    return env


def _parent_id() -> str | None:
    raw = os.environ.get("FREEHAND_SESSION") or ""
    if raw:
        path = Path(raw)
        if path.is_dir():
            return path.name
    return None


def _delegate_message(brief: str, worktree_branch: str | None) -> str:
    parts = []
    if worktree_branch:
        parts.append(f"You are working in a dedicated git worktree on branch {worktree_branch}. Leave your changes "
                     "there for the caller to review; do not push.")
    parts.append("You are a sub-agent for a delegated task. Your final reply is returned to the caller as your "
                 "report; the caller does not see your transcript. Work independently, state assumptions rather "
                 "than asking questions, and end with a concise report: what you did, files changed, tests run and "
                 "their results, and anything unresolved.")
    parts.append("<delegated_task>\n" + brief.strip() + "\n</delegated_task>")
    return "\n\n".join(parts) + "\n"


def _service_overrides(service: str, model: str | None) -> dict[str, Any]:
    preset = session.SERVICES.get(service)
    if preset is None:
        raise ValueError(f"Unknown service {service!r}; `freehand login` knows: "
                         + ", ".join(sorted(session.SERVICES)))
    extra = session.service_settings(service, model=model)
    out: dict[str, Any] = {"provider": preset["provider"]}
    out.update(extra)
    if model and "model" not in out:
        out["model"] = model
    return out


def _run_child(cmd: list[str], cwd: Path, env: dict[str, str], stdin_text: str,
               timeout: float) -> tuple[int, str, str, bool, bool]:
    """Returns (returncode, stdout, stderr, timed_out, interrupted)."""
    try:
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        return 1, "", f"could not start Freehand: {exc}", False, False
    try:
        out, err = proc.communicate(stdin_text, timeout=timeout if timeout > 0 else None)
        return int(proc.returncode or 0), out, err, False, False
    except subprocess.TimeoutExpired:
        _stop_child(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        return 124, out, err, True, False
    except KeyboardInterrupt:
        _stop_child(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        return 130, out, err, False, True


def _stop_child(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)       # lets the child agent close its turn and kill its own bash command
    except (OSError, ValueError):
        pass
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


def _parse_result(stdout: str) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            found = obj
    return found


def _usage_from_meta(session_dir: Path) -> dict[str, Any] | None:
    try:
        meta = json.loads((session_dir / ".state" / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return {k: meta.get(k) for k in USAGE_KEYS}


def _read_config(session_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((session_dir / "config.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember_parent(session_dir: Path, parent_id: str | None) -> None:
    if not parent_id:
        return
    try:
        path = session_dir / "session.json"
        info = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(info, dict):
            info["parent"] = parent_id
            path.write_text(json.dumps(info, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass


def _delegates_dir(parent_id: str | None) -> Path | None:
    if not parent_id:
        return None
    return session.sessions_dir() / parent_id / ".state" / "delegates"


def _brief_key(brief: str, cwd: Path) -> str:
    return hashlib.sha256((str(cwd) + "\0" + brief.strip()).encode("utf-8")).hexdigest()


def _pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _running_duplicate(parent_id: str | None, key: str) -> dict[str, Any] | None:
    """A live delegate of the same parent with the same brief and working directory, if one is still running."""
    folder = _delegates_dir(parent_id)
    if folder is None or not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not _pid_alive(data.get("pid")):
            try:
                path.unlink()
            except OSError:
                pass
            continue
        if data.get("key") == key:
            return data
    return None


def _record_delegate(parent_id: str | None, entry: dict[str, Any]) -> Path | None:
    folder = _delegates_dir(parent_id)
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{entry.get('session')}-{os.getpid()}.json"
        session._atomic_write_json(path, entry)
        return path
    except OSError:
        return None


def _tail(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…\n" + text[-limit:]


def run_delegate(brief: str, *, workdir: str | None = None, worktree: bool = False, branch: str | None = None,
                 resume: str | None = None, model: str | None = None, effort: str | None = None,
                 provider: str | None = None, api_base: str | None = None, api_key_env: str | None = None,
                 service: str | None = None, max_turns: int = DEFAULT_MAX_TURNS,
                 max_cost_usd: float | None = None, timeout: float = DEFAULT_TIMEOUT_S,
                 env_inherit: str | None = None, prompt_mode: str | None = None) -> dict[str, Any]:
    """Run one sub-agent and return its result object; `emit` writes it for a person or a calling model."""
    if not brief.strip():
        return _failure("No brief: write it to standard input, pass it as TASK, or use --brief FILE.")
    depth = session.subagent_depth()
    limit = session.subagent_max_depth()
    if depth >= limit:
        return _failure(f"Sub-agent depth limit reached ({depth} of {limit}); run this from a top-level session "
                        "or raise subagent_max_depth in settings.")
    if max_turns < 0:
        return _failure("--max-turns must be 0 (unlimited) or a positive number.")
    if timeout < 0:
        return _failure("--timeout must be 0 (no limit) or a positive number of seconds.")
    if max_cost_usd is not None and max_cost_usd <= 0:
        return _failure("--max-cost-usd must be greater than 0.")
    if env_inherit not in (None, "all", "core", "none"):
        return _failure("--env-inherit must be all, core or none.")
    if prompt_mode not in (None, "normal", "goal"):
        return _failure("--prompt-mode must be normal or goal.")
    if provider is not None and provider not in providers.PROVIDERS:
        return _failure(f"Unknown provider {provider!r}; choose one of {', '.join(providers.PROVIDERS)}.")
    if branch and not worktree:
        return _failure("--branch only applies with --worktree.")
    if worktree and workdir:
        return _failure("Give either --workdir or --worktree, not both.")
    if worktree and resume:
        return _failure("--worktree cannot be combined with --resume.")
    if resume and workdir:
        return _failure("--workdir cannot be combined with --resume; the session keeps its working directory.")
    if resume and (provider or api_base or api_key_env or service):
        return _failure("A resumed sub-agent keeps its provider; only --model and --effort can change.")

    base = Path.cwd().resolve()
    parent_id = _parent_id()
    delegate_file: Path | None = None
    existing: Path | None = None
    if resume:
        existing = session.find(resume)
        if existing is None:
            return _failure(f"No single session matches {resume!r} (see `freehand sessions --all`).")
        info = session.info(existing)
        child_workdir = Path(str(info.get("cwd") or base)).resolve()
        worktree_info = None
        overrides: dict[str, Any] = {}
        if model:
            overrides["model"] = model
        if effort:
            overrides["reasoning_effort"] = effort
    else:
        overrides = {}
        if service:
            try:
                overrides.update(_service_overrides(service, model))
            except ValueError as exc:
                return _failure(str(exc))
        selected_provider = provider or overrides.get("provider")
        if selected_provider:
            overrides["provider"] = selected_provider
        if api_base:
            overrides["api_base"] = api_base
        if api_key_env:
            overrides["api_key_env"] = api_key_env
        if model:
            overrides["model"] = model
        if effort:
            overrides["reasoning_effort"] = effort

        worktree_info: dict[str, str] | None = None
        base_root: Path | None = None
        branch_name = ""
        if worktree:
            try:
                base_root = gitflow.git_root(base)
            except (WorkbenchError, OSError, ValueError) as exc:
                return _failure(str(exc))
            branch_name = branch or ("subagent-" + time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex())
            child_workdir = base_root
        else:
            child_workdir = Path(workdir).expanduser().resolve() if workdir else base
            if not child_workdir.is_dir():
                return _failure(f"Working directory does not exist: {child_workdir}")
        key = _brief_key(brief, base_root if worktree else child_workdir)
        duplicate = _running_duplicate(parent_id, key)
        if duplicate is not None:
            return _failure(
                f"A sub-agent for this same brief is already running: session {duplicate.get('session')} "
                f"(pid {duplicate.get('pid')}). Wait for that one, read its report, or resume it with "
                f"`freehand delegate --resume {duplicate.get('session')}` instead of starting a second.",
                status="duplicate", session_id=str(duplicate.get("session") or ""),
                workdir=str(duplicate.get("cwd") or ""), worktree=worktree_info)
        trusted = (session.trust(base_root if base_root is not None else child_workdir) is True)
        overrides.update({"workdir": str(child_workdir), "max_turns": int(max_turns),
                          "project_instructions": trusted})
        if max_cost_usd is not None:
            overrides["max_cost_usd"] = float(max_cost_usd)
        if env_inherit is not None:
            policy: dict[str, Any] = {"inherit": env_inherit}
            if env_inherit != "all":
                policy["ignore_default_excludes"] = False
            overrides["shell_environment_policy"] = policy
        # Check credentials and the openai-chat shape before creating a worktree or session.
        preview = session.new_config(child_workdir, interactive=False, overrides=overrides)
        problem = session.credentials_problem(preview)
        if problem:
            return _failure(problem, workdir=str(child_workdir), worktree=worktree_info)
        if preview.get("provider") == providers.CHAT and not (preview.get("api_base") and preview.get("model")):
            return _failure("--provider openai-chat needs --api-base and --model (or a --service preset).",
                            workdir=str(child_workdir), worktree=worktree_info)
        if base_root is not None:
            try:
                child_workdir = gitflow.new_worktree(base_root, branch_name).resolve()
            except (WorkbenchError, OSError, ValueError) as exc:
                return _failure(str(exc))
            worktree_info = {"branch": branch_name, "path": str(child_workdir), "project": str(base_root)}
            overrides["workdir"] = str(child_workdir)
        try:
            deeper = (depth + 1) < limit
            if worktree_info:
                d = session.create(child_workdir, interactive=False, overrides=overrides, subagents=deeper,
                                   prompt_mode=prompt_mode or "normal", worktree={
                                       "project": worktree_info["project"],
                                       "branch": worktree_info["branch"], "base": ""})
            else:
                d = session.create(child_workdir, interactive=False, overrides=overrides, subagents=deeper,
                                   prompt_mode=prompt_mode or "normal")
        except Exception as exc:  # noqa: BLE001
            return _failure(f"Could not create the sub-agent session: {exc}", workdir=str(child_workdir),
                            worktree=worktree_info)
        _remember_parent(d, parent_id)
        delegate_file = _record_delegate(parent_id, {
            "key": key, "session": d.name, "pid": os.getpid(), "started": time.time(),
            "cwd": str(child_workdir), "model": model or str(_read_config(d).get("model") or "")})

    task = brief.strip() if existing is not None else (
        session.context_block(child_workdir, project=session.trust(
            Path(worktree_info["project"]) if worktree_info else child_workdir) is True)
        + _delegate_message(brief, worktree_info["branch"] if worktree_info else None))
    cmd = _child_command()
    if existing is not None:
        cmd += ["--resume", existing.name]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
    else:
        cmd += ["--resume", d.name]
    cmd += ["-p", "-", "--json"]
    target = existing if existing is not None else d
    try:
        returncode, stdout, stderr, timed_out, interrupted = _run_child(
            cmd, child_workdir, _child_env(depth), task, float(timeout))
    finally:
        if delegate_file is not None:
            try:
                delegate_file.unlink()
            except OSError:
                pass

    result_event = _parse_result(stdout)
    cfg = _read_config(target)
    model_out = (str(result_event.get("model") or "") if result_event else "") or str(cfg.get("model") or "")
    usage = (result_event.get("usage") if isinstance(result_event, dict) else None) or _usage_from_meta(target)
    if timed_out:
        status, exit_code, ok = "timeout", 124, False
        summary = f"Sub-agent timed out after {timeout:g}s; its session is {target.name}."
    elif interrupted:
        status, exit_code, ok = "interrupted", 130, False
        summary = f"Sub-agent interrupted; its session is {target.name}."
    else:
        status = str((result_event or {}).get("status") or ("error" if returncode else "done"))
        summary = str((result_event or {}).get("summary") or "").strip()
        ok = returncode == 0 and status in ("done", "replied")
        exit_code = 0 if ok else 1
        if not summary:
            if ok:
                summary = ""
            else:
                summary = _tail(stderr or stdout) or f"Sub-agent exited with status {returncode}."
        elif not ok:
            detail = _tail(stderr)
            if detail and detail not in summary:
                summary = summary + "\n" + detail
    return {"type": "subagent_result", "ok": ok, "status": status, "summary": summary,
            "session": target.name, "model": model_out or None, "usage": usage,
            "workdir": str(child_workdir), "worktree": worktree_info, "exit_code": exit_code}


def emit(result: dict[str, Any], *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    summary = str(result.get("summary") or "")
    if summary:
        print(summary, file=sys.stdout if result.get("ok") else sys.stderr)
    usage = result.get("usage") or {}
    bits = ["delegate:", str(result.get("status") or "error")]
    if result.get("model"):
        bits.append(f"· {result['model']}")
    if usage.get("model_calls") is not None:
        bits.append(f"· {usage['model_calls']} calls")
    cost = usage.get("cost_usd")
    if isinstance(cost, (int, float)):
        bits.append(f"· ${cost:.4f}" if cost < 1 else f"· ${cost:.2f}")
    if result.get("session"):
        bits.append(f"· session {result['session']}")
    print(" ".join(bits), file=sys.stderr)
    tree = result.get("worktree") or {}
    if tree.get("path"):
        print(f"delegate worktree: {tree['path']} (branch {tree.get('branch') or '?'})", file=sys.stderr)
