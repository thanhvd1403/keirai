#!/usr/bin/env python3
"""One headless keirai turn - no Telegram, no bot loop, JSON out.

This is the half the taskmarket dispatcher (~/bountywork/dispatcher.py)
spawns per task. It was part of the local (gitignored) working set and was
lost when the keirai data directory was wiped, so it is rebuilt here against
the contract the dispatcher actually relies on:

  in   --prompt-file FILE      the task brief + rules (the user message)
       --max-calls N           hard cap on tool calls          (default 200)
       --max-seconds S         hard wall clock for the turn    (default 600)
       --progress-file FILE    live status JSON, rewritten each round
       --work-dir DIR          chdir here - where the task's files live
       [--model provider/model] override cfg.default_model
       [--system-file FILE]    override the system prompt. The runner's own
                               ~/bountywork/runner/SYSTEM.md is what a task turn
                               must run under; the flag makes that binding
                               explicit instead of inheriting whatever
                               SYSTEM.md happens to sit next to the config.

  out  last stdout line is a single JSON object:
       {"ok": true, "text": ..., "tool_calls": N, "seconds": S}
       {"ok": false, "error": ..., "text": ..., "tool_calls": N, "seconds": S}

Session isolation: the runner project (~/bountywork/runner) carries its own
config.toml, SYSTEM.md, sessions.db and sessions/ - worker turns never write
into the bot's database. Each turn gets a fresh session slot (a synthetic
integer chat id, thread 0), matching the runner SYSTEM.md's "one task per
session" rule.

Progress shape (read by dispatcher.status_line): phase, turn, what, elapsed, at.
"""
import argparse
import json
import os
import random
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# The runner config must be chosen BEFORE keirai modules are imported:
# config.base_dir() is the directory of the config file, and that directory
# decides where sessions.db / sessions/ / cache/ land.
os.environ.setdefault(
    "KEIRAI_CONFIG",
    os.path.join(os.path.expanduser("~"), "bountywork", "runner", "config.toml"))

import config as config_mod        # noqa: E402
import providers as providers_mod  # noqa: E402
import sessions as sessions_mod    # noqa: E402
import textcalls                   # noqa: E402
import tools as tools_mod          # noqa: E402

REASONING_TAIL = 2000   # stored reasoning is display-length; keep the end
WHAT_CHARS = 160        # dispatcher truncates the progress line at 120


class Deadline(Exception):
    """Raised inside the loop when a budget (time or calls) is spent."""


def _now():
    return time.time()


def _trim(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def write_progress(path, phase, turn, what, started):
    """Rewrite the live status file atomically - the dispatcher edits the
    Telegram announcement from it while the turn is still running."""
    if not path:
        return
    payload = {"phase": phase, "turn": int(turn),
               "what": _trim(what, WHAT_CHARS),
               "elapsed": round(_now() - started, 1), "at": _now()}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def read_system_prompt(path, cfg):
    """The system prompt for this turn, as (text, source).

    An explicit --system-file wins: a task turn must run under the runner's
    rules (~/bountywork/runner/SYSTEM.md), and that file is not necessarily the
    SYSTEM.md that config.base_dir() resolves to. A missing override is loud
    rather than silent - falling back to the bot's prompt would let a worker
    turn run without any of the submission rules - so only an unset flag uses
    the config-dir prompt.
    """
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read().strip()
        except OSError as exc:
            raise SystemExit("system prompt override unreadable: %s (%s)"
                             % (path, exc))
        if not text:
            raise SystemExit("system prompt override is empty: %s" % path)
        return text, path
    return config_mod.system_prompt(cfg), os.path.join(
        config_mod.base_dir(cfg), config_mod.SYSTEM_FILE)


def resolve_provider(cfg, model_full):
    """(provider, api_key, model_id) with the same go-first key fallback the
    bot uses - keys are endpoint-bound, so a missing key means another route."""
    provider, model_id = model_full.split("/", 1)
    key = cfg.provider_key(provider)
    if not key:
        alt = "go" if provider != "go" else "zen"
        alt_key = cfg.provider_key(alt)
        if alt_key:
            return alt, alt_key, model_id
    return provider, key, model_id


def alternate_provider(cfg, provider, model_id):
    alt = "go" if provider != "go" else "zen"
    key = cfg.provider_key(alt)
    if not key:
        return None
    try:
        models, _ = providers_mod.cached_models(
            alt, key, config_mod.cache_dir(cfg))
    except Exception:
        return None
    return (alt, key) if any(m.get("id") == model_id for m in models) else None


def store_reasoning(msg, reasoning):
    """The DeepSeek route refuses a history where some assistant messages
    carry reasoning_content and others do not, so the key is always written."""
    msg["reasoning_content"] = (reasoning or "")[-REASONING_TAIL:]


def run(args):
    started = _now()
    deadline = started + max(1, args.max_seconds)

    if args.work_dir:
        os.makedirs(args.work_dir, exist_ok=True)
        os.chdir(args.work_dir)

    with open(args.prompt_file, encoding="utf-8") as fh:
        prompt = fh.read()
    if not prompt.strip():
        return {"ok": False, "error": "empty prompt file", "text": "",
                "tool_calls": 0, "seconds": 0.0}

    cfg = config_mod.load()
    store = sessions_mod.Store(config_mod.sessions_path(cfg))

    # a fresh slot per turn: worker turns are independent, and a shared slot
    # would carry one task's files and dead ends into the next one
    chat_id = secrets.randbelow(2 ** 31 - 1) + 1
    thread_id = 0
    title = _trim(prompt.split("title: ", 1)[-1].splitlines()[0], 60) \
        if "title: " in prompt else "headless task"
    store.create_session(chat_id, thread_id, name=title)
    session_id = store.ensure_meta(chat_id, thread_id).get("session_id")

    model_full = args.model or cfg.default_model
    provider, api_key, model_id = resolve_provider(cfg, model_full)
    if not api_key:
        store.close()
        return {"ok": False, "error": "no API key for provider %r" % provider,
                "text": "", "tool_calls": 0, "seconds": round(_now() - started, 1)}

    tool_specs = tools_mod.available_specs(cfg) if cfg.tools_enabled else None
    declared = {s.get("function", {}).get("name") for s in (tool_specs or [])}
    ctx = {"session_id": session_id, "spill_session": session_id,
           "interrupt": lambda: False}

    sys_text, sys_source = read_system_prompt(args.system_file, cfg)
    messages = ([{"role": "system", "content": sys_text}] if sys_text else []) \
        + [{"role": "user", "content": prompt}]
    history = [{"role": "user", "content": prompt}]

    calls = 0
    rounds = 0
    answer = ""
    switched = False
    write_progress(args.progress_file, "start", 0, "reading the brief", started)

    while True:
        if calls >= args.max_calls:
            break
        if _now() > deadline:
            break
        prompt_msgs = messages + [{
            "role": "user",
            "content": "[time] now: %s UTC\ntool calls used: %d/%d"
                        % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                           calls, args.max_calls)}]
        while True:
            usage = {}
            try:
                answer, reasoning, tcs = providers_mod.chat(
                    provider, api_key, model_id, prompt_msgs,
                    session_id=session_id, tools=tool_specs or None,
                    usage_out=usage)
                break
            except providers_mod.ProviderError as exc:
                alt = None if switched else alternate_provider(cfg, provider, model_id)
                if alt is None:
                    store.close()
                    return {"ok": False, "error": "%s: %s" % (provider, exc),
                            "text": (answer or "")[-500:], "tool_calls": calls,
                            "seconds": round(_now() - started, 1)}
                switched = True
                provider, api_key = alt

        if not tcs:
            tcs, answer = textcalls.recover(answer)
            if not tcs:
                break

        rounds += 1
        tc_msg = {"role": "assistant", "content": answer or "",
                  "tool_calls": [{"id": t["id"], "type": "function",
                                  "function": {"name": t["name"],
                                               "arguments": json.dumps(t["arguments"])}}
                                 for t in tcs]}
        store_reasoning(tc_msg, reasoning)
        messages.append(tc_msg)
        history.append(tc_msg)

        for call in tcs:
            if calls >= args.max_calls or _now() > deadline:
                break
            calls += 1
            name = call["name"]
            preview = tools_mod.preview(name, call["arguments"])
            write_progress(args.progress_file, "working", calls,
                           "%s %s" % (name, preview), started)
            if name not in declared:
                result = "error: tool %r is not available in this turn" % name
            else:
                ctx.pop("_spill", None)
                result = tools_mod.execute(cfg, name, call["arguments"], ctx)
                spill = ctx.pop("_spill", None)
                if spill:
                    result = ("%s\n[full output saved to %s (%d bytes)]"
                              % (result, spill[0], spill[1]))
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": result})
            history.append({"role": "tool", "tool_call_id": call["id"],
                            "content": result})
        if calls >= args.max_calls or _now() > deadline:
            write_progress(args.progress_file, "budget", calls,
                           "tool budget spent, asking for the verdict", started)
            # one last, tool-free round so the turn still reports a verdict
            try:
                answer, reasoning, _ = providers_mod.chat(
                    provider, api_key, model_id,
                    messages + [{"role": "user",
                                 "content": "[budget] no tool calls left. Report "
                                            "your VERDICT/WHAT/ENTRY lines now."}],
                    session_id=session_id)
                break
            except Exception:
                break

    if not (answer or "").strip():
        answer = ""

    store.save_session(chat_id, thread_id, model_full,
                       [{"role": "assistant", "content": answer}])
    store.close()
    write_progress(args.progress_file, "done", calls, "finished", started)
    return {"ok": True, "text": answer, "tool_calls": calls,
            "seconds": round(_now() - started, 1)}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="headless", description=__doc__)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--max-calls", type=int, default=200)
    parser.add_argument("--max-seconds", type=int, default=600)
    parser.add_argument("--progress-file", default="")
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--system-file", default="",
                        help="system prompt override (the runner's SYSTEM.md)")
    args = parser.parse_args(argv)

    try:
        result = run(args)
    except KeyboardInterrupt:
        result = {"ok": False, "error": "interrupted", "text": "",
                  "tool_calls": 0, "seconds": 0.0}
    except Exception as exc:                       # noqa: BLE001
        result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                  "text": "", "tool_calls": 0, "seconds": 0.0}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
