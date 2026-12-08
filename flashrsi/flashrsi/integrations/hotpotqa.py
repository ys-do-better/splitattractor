"""Connect native harness shell tools to a user-configured Wikipedia search API."""

import asyncio
import copy
import json
import math
import shlex
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.request import Request, build_opener

from flashrsi._records import _redact, _secrets
from flashrsi.integrations import _web_tools
from flashrsi.integrations._browsecomp_web import _body, _http_url, _NoRedirect


def _search(config, query, top_k):
    headers = {"Content-Type": "application/json", **config.get("headers", {})}
    if config.get("api_key"):
        headers["Authorization"] = "Bearer " + config["api_key"]
    request = Request(
        config["url"], json.dumps({"query": query, "top_k": top_k}).encode(), headers
    )
    with build_opener(_NoRedirect()).open(
        request, timeout=config["timeout"]
    ) as response:
        value = json.loads(_body(response))
    results = value["results"]
    if not isinstance(results, list):
        raise ValueError("Search response requires a results list")
    public = []
    for item in results[:top_k]:
        title, sentences, ids = item["title"], item["sentences"], item["sentence_ids"]
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(sentences, list)
            or not isinstance(ids, list)
            or len(sentences) != len(ids)
            or len(set(ids)) != len(ids)
            or any(not isinstance(text, str) for text in sentences)
            or any(type(index) is not int or index < 0 for index in ids)
        ):
            raise ValueError(
                "Search results need titles, sentences and original sentence_ids"
            )
        # No backend-specific fields, oracle hints or credentials enter the trace.
        public.append({"title": title, "sentences": sentences, "sentence_ids": ids})
    return {"results": public}


def _parse_dsh_search_command(command: str, default_top_k: int) -> dict:
    """Parse a HotpotQA fullwiki search command for host-side DSH execution."""
    text = command.strip()
    if not text:
        raise ValueError("Empty search command")
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Search JSON must be an object")
        query = parsed.get("query")
        top_k = parsed.get("top_k", default_top_k)
        return {"action": "search", "query": query, "top_k": top_k}
    tokens = shlex.split(text)
    if "search" in tokens:
        idx = tokens.index("search")
        tokens = tokens[idx + 1 :]
    else:
        raise ValueError(
            'HotpotQA fullwiki only supports `search "your query" [--top-k N]`'
        )
    top_k = default_top_k
    query_parts: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--top-k", "-k"):
            if i + 1 >= len(tokens):
                raise ValueError("--top-k requires an integer")
            top_k = int(tokens[i + 1])
            i += 2
        elif tok.startswith("--top-k="):
            top_k = int(tok.split("=", 1)[1])
            i += 1
        elif tok.startswith("-"):
            raise ValueError(f"Unsupported search option: {tok}")
        else:
            query_parts.append(tok)
            i += 1
    query = " ".join(query_parts).strip()
    if not query:
        raise ValueError("Search requires a non-empty query")
    return {"action": "search", "query": query, "top_k": top_k}


def bind(agent, benchmark):
    from flashrsi.agents.deepseek_harness import DeepSeekHarness, _resolve_dsh_api_key
    from flashrsi.agents.metacorsi.miniagent import MetaCoRSIMiniAgent
    from flashrsi.integrations._hosted_dsh import run_hosted_dsh_loop
    from flashrsi.integrations._hosted_miniagent import run_hosted_miniagent

    is_dsh = isinstance(agent, DeepSeekHarness)
    is_hosted_miniagent = isinstance(agent, MetaCoRSIMiniAgent)
    if is_dsh:
        if not _resolve_dsh_api_key(agent.config.get("llm")):
            raise ValueError(
                "Set agent.llm.api_key or METACORSI_DSH_API_KEY for DeepSeek Harness"
            )
    elif not is_hosted_miniagent:
        _web_tools._check_target(agent, "HotpotQA fullwiki")
    config = copy.deepcopy(dict(benchmark.config.get("retrieval", {})))
    _http_url(config.get("url", ""))
    if (
        not isinstance(config.get("corpus_version"), str)
        or not config["corpus_version"].strip()
    ):
        raise ValueError("HotpotQA fullwiki requires retrieval.corpus_version")
    timeout = config.setdefault("timeout", 30)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("retrieval.timeout must be positive and finite")
    count = config.setdefault("top_k", 10)
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError("retrieval.top_k must be between 1 and 100")
    secrets = sorted(set(_secrets(config)), key=len, reverse=True)

    async def run(target, task):
        if benchmark._tasks_by_id.get(task.task_id) != task:
            raise ValueError("HotpotQA requires a loaded benchmark Task")

        def respond(raw):
            try:
                value = json.loads(raw)
                if value["action"] != "search":
                    raise ValueError("HotpotQA fullwiki only supports search")
                query = value["query"]
                top_k = value.get("top_k")
                top_k = count if top_k is None else top_k
                if (
                    not isinstance(query, str)
                    or not query.strip()
                    or type(top_k) is not int
                    or not 1 <= top_k <= 100
                ):
                    raise ValueError(
                        "Search requires query and top_k between 1 and 100"
                    )
                return _redact(_search(config, query, top_k), secrets)
            except Exception as exc:
                return {"error": f"Search failed ({type(exc).__name__})"}

        if is_dsh:
            dsh_prompt = (
                task.question
                + '\n\nSearch tool: emit commands like `search "your query" --top-k '
                + str(count)
                + "`. Results preserve article titles and original zero-based sentence_ids. "
                "No reference answer or supporting facts are available through this tool. "
                'When finished, set done=true and final_answer={"answer": "short answer", '
                '"sp": [["article title", 0], ...]}.'
            )

            async def search_exec(command: str, *, timeout_sec: int = 60):
                try:
                    payload = _parse_dsh_search_command(command, count)
                except Exception as exc:
                    err = {"error": str(exc)}
                    return SimpleNamespace(
                        return_code=126,
                        stdout=json.dumps(err, ensure_ascii=False),
                        stderr="",
                    )
                reply = await asyncio.to_thread(
                    respond, json.dumps(payload, ensure_ascii=False)
                )
                return SimpleNamespace(
                    return_code=1 if isinstance(reply, dict) and "error" in reply else 0,
                    stdout=json.dumps(reply, ensure_ascii=False),
                    stderr="",
                )

            with TemporaryDirectory(prefix="flashrsi-hotpotqa-dsh-") as tmp:
                result, _ = await run_hosted_dsh_loop(
                    target=target,
                    task=task,
                    prompt=dsh_prompt,
                    exec_fn=search_exec,
                    logs_dir=Path(tmp) / "dsh_logs",
                    benchmark_name="hotpotqa",
                    command_timeout_sec=int(timeout) + 15,
                )
        elif is_hosted_miniagent:
            mini_prompt = (
                task.question
                + '\n\nSearch tool: call the `search` tool with `{"query": "your query", "top_k": '
                + str(count)
                + "}` (top_k optional). Results preserve article titles and original zero-based "
                "sentence_ids. No reference answer or supporting facts are available through this tool."
            )

            async def search_tool(args, _ctx):
                payload = {
                    "action": "search",
                    "query": (args or {}).get("query", ""),
                    "top_k": (args or {}).get("top_k", count),
                }
                reply = await asyncio.to_thread(
                    respond, json.dumps(payload, ensure_ascii=False)
                )
                return json.dumps(reply, ensure_ascii=False)

            result = await run_hosted_miniagent(
                target,
                task,
                mini_prompt,
                shell=None,
                extra_tools={"search": search_tool},
                benchmark_name="hotpotqa",
                force_answer=True,
            )
        else:
            command = _web_tools._command(timeout + 5)
            prompt = (
                task.question
                + f'\n\nSearch tool: run {command} search "your query" [--top-k N] using your shell tool. Results preserve article titles and original sentence_ids. No reference answer or supporting facts are available through this tool.'
            )
            result = await _web_tools._run_with_relay(target, prompt, respond)

        return replace(
            result,
            output=_redact(result.output, secrets),
            messages=_redact(result.messages, secrets),
            usage=_redact(result.usage, secrets),
            error_message=_redact(result.error_message, secrets),
        )

    agent._env_runner = run
