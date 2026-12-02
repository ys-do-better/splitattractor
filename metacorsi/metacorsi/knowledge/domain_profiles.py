from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class DomainProfile:
    """Pluggable per-benchmark capability, causal, diagnostic, and symbol profile.

    Decouples MetaCoRSI / Split-Attractor from DeepSWE-only regexes so the same
    working-memory controller works across code, terminal, tool/API, QA/search,
    and interactive-environment benchmarks.
    """

    benchmark: str
    family: str
    capability_patterns: tuple[tuple[str, tuple[str, ...]], ...]
    causal_cues: tuple[tuple[str, tuple[str, ...]], ...]
    diagnostic_patterns: tuple[re.Pattern[str], ...]
    symbol_patterns: tuple[re.Pattern[str], ...]
    default_stagnation_ratio: float = 0.08
    max_residual_novel: float = 0.28
    max_residual_known: float = 0.12
    max_stagnation_steps: int | None = None
    strict_v25_code_gate: bool = False

    def has_diagnostic_evidence(self, text: str) -> bool:
        if not text or not text.strip():
            return False
        return any(pattern.search(text) for pattern in self.diagnostic_patterns)

    def extract_symbols(self, text: str, limit: int = 6) -> tuple[str, ...]:
        if not text or not text.strip():
            return ()
        found: list[str] = []
        for pattern in self.symbol_patterns:
            for match in pattern.finditer(text):
                value = match.group(1) if match.lastindex else match.group(0)
                value = value.strip().strip("\"'`()[]{}")
                if value and value not in found:
                    found.append(value)
                if len(found) >= limit:
                    return tuple(found)
        return tuple(found)


# Shared explicit harness markers recognized across all benchmarks.
_HARNESS_MARKERS = re.compile(
    r"(?:METACORSI_CONFIRMED_FAILURE_EVIDENCE|METACORSI RCA|RCA FOCUSED GATE BLOCKED)",
    re.M,
)

# ---------------------------------------------------------------------------
# 1. Code / SWE Profile (DeepSWE, SWE-bench, SWE-bench Pro, Multi-SWE-bench)
# ---------------------------------------------------------------------------
_CODE_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("parsing-schema", ("parse", "parser", "config", "html", "json", "schema", "format", "syntax", "grammar")),
    ("cache-state", ("cache", "memo", "provider", "result", "invalidate", "evict")),
    ("async-lifecycle", ("async", "task", "snapshot", "cancel", "lifecycle", "await", "promise", "coroutine")),
    ("binding-type", ("alias", "mapping", "variable", "binding", "typed", "argument", "generic", "annotation")),
    ("transformation-roundtrip", ("css", "shorthand", "expand", "compress", "roundtrip", "serialize", "deserialize")),
    ("dependency-policy", ("action", "pin", "dependency", "workflow", "policy", "permission", "delegation")),
    ("security-analysis", ("nosec", "taint", "security", "bandit", "directive", "sanitize", "auth")),
    ("query-orm-model", ("django", "queryset", "migration", "model", "field", "sql", "database", "orm")),
    ("symbolic-numeric", ("sympy", "matrix", "equation", "solve", "numeric", "float", "precision", "tensor")),
    ("concurrency-io", ("thread", "lock", "deadlock", "race", "stream", "socket", "buffer", "timeout")),
)

# Pure V25-Lenient (8d659a0) lean causal cues for DeepSWE: avoids high-frequency
# traceback tokens like "none", "null", "build", "handler", "legacy" that cause
# widespread false-positive locus matches on routine code failures.
_DEEPSWE_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("normalization", ("normalize", "normalization", "tokenize", "canonical")),
    ("dispatch-registration", ("dispatch", "register", "registration", "export", "public")),
    ("state-propagation", ("state", "context", "propagate", "recursive", "scope")),
    ("boundary-decision", ("boundary", "edge", "implicit", "precedence")),
    ("validation-preservation", ("validate", "validation", "regression", "preserve", "compatibility")),
    ("materialization", ("patch", "materialize", "checkpoint", "implementation")),
)

_CODE_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("normalization", ("normalize", "normalization", "tokenize", "canonical", "canonicalize")),
    ("dispatch-registration", ("dispatch", "register", "registration", "export", "public", "route")),
    ("state-propagation", ("state", "context", "propagate", "recursive", "scope", "inherit")),
    ("boundary-decision", ("boundary", "edge", "implicit", "precedence", "off-by-one", "overflow")),
    ("validation-preservation", ("validate", "validation", "regression", "preserve", "compatibility")),
    ("materialization", ("patch", "materialize", "checkpoint", "implementation", "compile")),
)

_DEEPSWE_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"(?:^|\n)\s*(?:Traceback \(most recent call last\):|AssertionError\b|TypeError:|"
        r"ValueError:|KeyError:|AttributeError:|RuntimeError:|ImportError:|SyntaxError:|"
        r"FAILED\b|FAIL:|--- FAIL:|E\s+assert\b|panic:|error\[E\d+\]:)",
        re.M,
    ),
)

_CODE_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"(?:^|\n)\s*(?:Traceback \(most recent call last\):|AssertionError\b|TypeError:|"
        r"ValueError:|KeyError:|AttributeError:|RuntimeError:|ImportError:|SyntaxError:|"
        r"FAILED\b|FAIL:|--- FAIL:|E\s+assert\b|panic:|error\[E\d+\]:|"
        r"Exception in thread\b|java\.lang\.\w+Exception|ReferenceError:|RangeError:|"
        r"Expected\s+.+\s+(?:to\s+equal|to\s+be|but\s+got|received)\b|"
        r"Segmentation fault|undefined reference to|compilation terminated)",
        re.M,
    ),
)

_CODE_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[\w@.-]+(?:/[\w@.{}-]+)+\.(?:py|go|rs|ts|tsx|js|jsx|java|c|cc|cpp|h|hpp|rb|php|cs|kt)\b"),
    re.compile(r"\b(?:def|class|func|function|interface|type|struct|enum)\s+([A-Za-z_][\w$]{2,48})\b"),
)

# ---------------------------------------------------------------------------
# 2. Terminal / OS / CLI Profile (Terminal-Bench)
# ---------------------------------------------------------------------------
_TERMINAL_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("shell-environment", ("bash", "zsh", "env", "path", "shell", "export", "profile", "script", "cron")),
    ("filesystem-permissions", ("chmod", "chown", "symlink", "mount", "inode", "permission", "directory", "archive", "tar")),
    ("build-toolchain", ("make", "cmake", "gcc", "clang", "cargo", "pip", "apt", "dpkg", "compile", "linker")),
    ("network-service", ("port", "socket", "nginx", "http", "curl", "dns", "ssh", "tls", "daemon", "systemd")),
    ("data-processing", ("csv", "json", "sqlite", "awk", "sed", "jq", "parquet", "regex", "encode", "utf")),
    ("container-runtime", ("docker", "container", "cgroup", "namespace", "image", "volume", "entrypoint")),
    ("parsing-schema", ("parse", "config", "yaml", "toml", "ini", "xml", "format")),
)

_TERMINAL_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("environment-config", ("env", "path", "locale", "version", "config", "flag", "variable", "missing")),
    ("permission-path", ("permission", "denied", "symlink", "path", "root", "writable", "directory", "exists")),
    ("dependency-build", ("linker", "library", "header", "package", "dependency", "compile", "symbol", "build")),
    ("state-propagation", ("state", "daemon", "process", "pid", "restart", "persist", "reload", "service")),
    ("boundary-decision", ("boundary", "quoting", "escape", "newline", "encoding", "truncat", "limit", "timeout")),
    ("validation-preservation", ("verify", "checksum", "exit", "regression", "preserve", "idempotent", "format")),
)

_TERMINAL_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"(?:^|\n)\s*(?:rc=[1-9]\d*|exit\s+(?:code|status)\s+[1-9]\d*|"
        r".*:\s*(?:command not found|No such file or directory|Permission denied|"
        r"cannot open|Operation not permitted|Address already in use|Connection refused)|"
        r"Traceback \(most recent call last\):|AssertionError\b|FAILED\b|FAIL:|"
        r"error:|fatal:|Segmentation fault|make\[\d+\]: \*\*\*)",
        re.M | re.I,
    ),
)

_TERMINAL_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:/[\w.@+-]+){2,}"),
    re.compile(r"\b[\w@.-]+(?:/[\w@.{}-]+)+\.(?:sh|py|c|cpp|go|rs|conf|cfg|yml|yaml|json|toml|service|sql)\b"),
)

# ---------------------------------------------------------------------------
# 3. Tool / API / Policy Profile (AppWorld, Tau2, Tau3-Banking, BFCL, Workbench)
# ---------------------------------------------------------------------------
_TOOL_API_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("api-auth-scope", ("token", "login", "auth", "unauthorized", "forbidden", "account", "credential", "session")),
    ("pagination-aggregation", ("page", "pagination", "limit", "offset", "cursor", "total", "aggregate", "sum", "count")),
    ("cross-app-state", ("venmo", "spotify", "gmail", "amazon", "splitwise", "phone", "contacts", "calendar", "sync")),
    ("schema-validation", ("parameter", "schema", "payload", "required", "invalid", "field", "json", "format")),
    ("policy-constraint", ("policy", "refund", "cancel", "eligibility", "booking", "reservation", "tier", "compliance", "rule")),
    ("temporal-ordering", ("date", "timestamp", "before", "after", "schedule", "recent", "latest", "deadline", "window")),
    ("transaction-idempotency", ("transfer", "payment", "order", "invoice", "duplicate", "balance", "ledger", "transaction")),
)

_TOOL_API_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pagination-completeness", ("page", "pagination", "offset", "limit", "cursor", "truncated", "remaining", "all")),
    ("policy-constraint", ("policy", "rule", "eligible", "ineligible", "forbidden", "denied", "approval", "constraint")),
    ("schema-parameter", ("parameter", "argument", "schema", "required", "missing", "invalid", "unexpected", "type")),
    ("state-propagation", ("state", "context", "sync", "stale", "updated", "refresh", "cascade", "dependent")),
    ("boundary-decision", ("boundary", "empty", "zero", "duplicate", "conflict", "tie", "ambiguous", "threshold")),
    ("validation-preservation", ("verify", "confirm", "recheck", "preserve", "rollback", "consistency", "audit")),
)

_TOOL_API_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"(?:status_code\s*[:=]\s*[45]\d\d|\bHTTP\s+[45]\d\d\b|"
        r"(?:^|\n)\s*(?:Traceback \(most recent call last\):|AssertionError\b|APIError\b|"
        r"ValidationError\b|PermissionError\b|KeyError:|TypeError:|ValueError:|"
        r"HTTPError\b|RequestException\b|ToolError\b|FAILED\b)|"
        r"\b(?:Unauthorized|Forbidden|Not Found|Bad Request|Unprocessable Entity|"
        r"invalid parameter|missing required|policy violation|cannot be cancelled|"
        r"insufficient funds|already exists|not eligible)\b)",
        re.M | re.I,
    ),
)

_TOOL_API_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bapis\.([a-z_][\w]*\.[a-z_][\w]*)\b"),
    re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+(/[\w/{}.-]+)"),
    re.compile(r"\b([a-z][a-z0-9_]{2,32}_(?:id|token|account|order|booking|song|playlist|message))\b"),
)

# ---------------------------------------------------------------------------
# 4. QA / Multi-Hop Retrieval Profile (HotpotQA, SearchQA, MuSiQue, 2Wiki)
# ---------------------------------------------------------------------------
_QA_SEARCH_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("multihop-bridge", ("bridge", "hop", "chain", "linked", "who", "founded", "directed", "located", "parent")),
    ("comparison-aggregation", ("compare", "both", "same", "earlier", "older", "higher", "more", "difference", "shared")),
    ("entity-disambiguation", ("disambiguate", "homonym", "refer", "alias", "distinct", "ambiguity", "title")),
    ("temporal-fact", ("year", "born", "died", "released", "established", "century", "when", "date", "era")),
    ("evidence-verification", ("verify", "conflict", "contradict", "source", "citation", "passage", "snippet", "ground")),
)

_QA_SEARCH_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bridge-entity", ("bridge", "intermediate", "missing", "entity", "link", "hop", "redirect")),
    ("evidence-conflict", ("conflict", "contradict", "disagree", "mismatch", "inconsistent", "ambiguous")),
    ("query-reformulation", ("empty", "no results", "irrelevant", "broad", "narrow", "reformulate", "retry")),
    ("temporal-constraint", ("date", "year", "before", "after", "timeline", "chronological", "older", "earlier")),
    ("boundary-decision", ("exact", "span", "alias", "unit", "qualifier", "scope", "partial")),
)

_QA_SEARCH_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"\b(?:no results found|0 results|empty search|no matching (?:documents|passages|pages)|"
        r"contradictory|conflicting evidence|ambiguous entity|needs disambiguation|"
        r"not mentioned in|insufficient evidence|missing bridge|verification failed|"
        r"low confidence|unresolved entity|query returned empty)\b",
        re.I,
    ),
)

_QA_SEARCH_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\"([A-Z][^\"\n]{2,60})\""),
    re.compile(r"\bquery\s*[:=]\s*['\"]([^'\"]{3,80})['\"]", re.I),
    re.compile(r"\b(?:page|doc|article|entity)\s*[:=]\s*([A-Za-z0-9_ ()-]{3,50})", re.I),
)

# ---------------------------------------------------------------------------
# 5. Interactive Environment Profile (ALFWorld, WebShop)
# ---------------------------------------------------------------------------
_INTERACTIVE_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("navigation-search", ("go", "look", "examine", "room", "shelf", "drawer", "cabinet", "search", "browse")),
    ("precondition-unlock", ("open", "close", "unlock", "toggle", "put", "take", "inventory", "holding")),
    ("object-state-transform", ("heat", "cool", "clean", "slice", "microwave", "fridge", "sink", "wash")),
    ("attribute-filter", ("price", "size", "color", "rating", "filter", "option", "buy", "cart", "product")),
    ("goal-verification", ("goal", "target", "verify", "place", "deliver", "checkout", "complete")),
)

_INTERACTIVE_CAUSAL_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("precondition-missing", ("closed", "locked", "not holding", "cannot", "invalid", "empty", "missing")),
    ("search-backtrack", ("nothing", "not found", "already checked", "backtrack", "unvisited", "dead end")),
    ("state-propagation", ("heated", "cooled", "cleaned", "state", "inventory", "selected", "cart")),
    ("boundary-decision", ("price", "budget", "attribute", "exact", "constraint", "mismatch", "wrong")),
)

_INTERACTIVE_DIAGNOSTIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    _HARNESS_MARKERS,
    re.compile(
        r"\b(?:Nothing happens|You can'?t|Invalid action|not admissible|is closed|is locked|"
        r"not found|cannot be|doesn'?t match|out of budget|wrong option|failed to|dead end)\b",
        re.I,
    ),
)

_INTERACTIVE_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b([a-z]+(?:_[a-z]+)*\s+\d+)\b"),
    re.compile(r"\b(?:asin|item|product|room|receptacle)\s*[:=]\s*([A-Za-z0-9_-]{2,40})", re.I),
)

# ---------------------------------------------------------------------------
# Profile Registry
# ---------------------------------------------------------------------------
_PROFILES: dict[str, DomainProfile] = {
    "deepswe": DomainProfile(
        benchmark="deepswe",
        family="code",
        capability_patterns=_CODE_CAPABILITIES,
        causal_cues=_DEEPSWE_CAUSAL_CUES,
        diagnostic_patterns=_DEEPSWE_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_CODE_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.08,
        max_residual_novel=0.28,
        max_residual_known=0.12,
        max_stagnation_steps=2,
        strict_v25_code_gate=True,
    ),
    "swe_bench": DomainProfile(
        benchmark="swe_bench",
        family="code",
        capability_patterns=_CODE_CAPABILITIES,
        causal_cues=_CODE_CAUSAL_CUES,
        diagnostic_patterns=_CODE_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_CODE_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.08,
        max_residual_novel=0.28,
        max_residual_known=0.12,
    ),
    "swe_bench_pro": DomainProfile(
        benchmark="swe_bench_pro",
        family="code",
        capability_patterns=_CODE_CAPABILITIES,
        causal_cues=_CODE_CAUSAL_CUES,
        diagnostic_patterns=_CODE_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_CODE_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.08,
        max_residual_novel=0.28,
        max_residual_known=0.12,
    ),
    "terminal_bench": DomainProfile(
        benchmark="terminal_bench",
        family="terminal",
        capability_patterns=_TERMINAL_CAPABILITIES,
        causal_cues=_TERMINAL_CAUSAL_CUES,
        diagnostic_patterns=_TERMINAL_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_TERMINAL_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.08,
        max_residual_novel=0.26,
        max_residual_known=0.12,
    ),
    "appworld": DomainProfile(
        benchmark="appworld",
        family="tool_api",
        capability_patterns=_TOOL_API_CAPABILITIES,
        causal_cues=_TOOL_API_CAUSAL_CUES,
        diagnostic_patterns=_TOOL_API_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_TOOL_API_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.08,
        max_residual_novel=0.25,
        max_residual_known=0.12,
    ),
    "tau2": DomainProfile(
        benchmark="tau2",
        family="tool_api",
        capability_patterns=_TOOL_API_CAPABILITIES,
        causal_cues=_TOOL_API_CAUSAL_CUES,
        diagnostic_patterns=_TOOL_API_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_TOOL_API_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.10,
        max_residual_novel=0.22,
        max_residual_known=0.10,
    ),
    "tau3_banking": DomainProfile(
        benchmark="tau3_banking",
        family="tool_api",
        capability_patterns=_TOOL_API_CAPABILITIES,
        causal_cues=_TOOL_API_CAUSAL_CUES,
        diagnostic_patterns=_TOOL_API_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_TOOL_API_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.10,
        max_residual_novel=0.22,
        max_residual_known=0.10,
    ),
    "bfcl": DomainProfile(
        benchmark="bfcl",
        family="tool_api",
        capability_patterns=_TOOL_API_CAPABILITIES,
        causal_cues=_TOOL_API_CAUSAL_CUES,
        diagnostic_patterns=_TOOL_API_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_TOOL_API_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.12,
        max_residual_novel=0.20,
        max_residual_known=0.10,
    ),
    "hotpotqa": DomainProfile(
        benchmark="hotpotqa",
        family="qa_search",
        capability_patterns=_QA_SEARCH_CAPABILITIES,
        causal_cues=_QA_SEARCH_CAUSAL_CUES,
        diagnostic_patterns=_QA_SEARCH_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_QA_SEARCH_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.20,
        max_residual_novel=0.16,
        max_residual_known=0.08,
    ),
    "searchqa": DomainProfile(
        benchmark="searchqa",
        family="qa_search",
        capability_patterns=_QA_SEARCH_CAPABILITIES,
        causal_cues=_QA_SEARCH_CAUSAL_CUES,
        diagnostic_patterns=_QA_SEARCH_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_QA_SEARCH_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.20,
        max_residual_novel=0.16,
        max_residual_known=0.08,
    ),
    "musique": DomainProfile(
        benchmark="musique",
        family="qa_search",
        capability_patterns=_QA_SEARCH_CAPABILITIES,
        causal_cues=_QA_SEARCH_CAUSAL_CUES,
        diagnostic_patterns=_QA_SEARCH_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_QA_SEARCH_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.16,
        max_residual_novel=0.18,
        max_residual_known=0.08,
    ),
    "alfworld": DomainProfile(
        benchmark="alfworld",
        family="interactive_env",
        capability_patterns=_INTERACTIVE_CAPABILITIES,
        causal_cues=_INTERACTIVE_CAUSAL_CUES,
        diagnostic_patterns=_INTERACTIVE_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_INTERACTIVE_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.10,
        max_residual_novel=0.22,
        max_residual_known=0.10,
    ),
    "webshop": DomainProfile(
        benchmark="webshop",
        family="interactive_env",
        capability_patterns=_INTERACTIVE_CAPABILITIES,
        causal_cues=_INTERACTIVE_CAUSAL_CUES,
        diagnostic_patterns=_INTERACTIVE_DIAGNOSTIC_PATTERNS,
        symbol_patterns=_INTERACTIVE_SYMBOL_PATTERNS,
        default_stagnation_ratio=0.12,
        max_residual_novel=0.20,
        max_residual_known=0.10,
    ),
}

_GENERAL_PROFILE = DomainProfile(
    benchmark="general",
    family="general",
    capability_patterns=tuple(
        dict.fromkeys(
            (
                *_CODE_CAPABILITIES,
                *_TERMINAL_CAPABILITIES,
                *_TOOL_API_CAPABILITIES,
                *_QA_SEARCH_CAPABILITIES,
                *_INTERACTIVE_CAPABILITIES,
            )
        )
    ),
    causal_cues=tuple(
        dict.fromkeys(
            (
                *_CODE_CAUSAL_CUES,
                *_TERMINAL_CAUSAL_CUES,
                *_TOOL_API_CAUSAL_CUES,
                *_QA_SEARCH_CAUSAL_CUES,
                *_INTERACTIVE_CAUSAL_CUES,
            )
        )
    ),
    diagnostic_patterns=(
        _HARNESS_MARKERS,
        *_CODE_DIAGNOSTIC_PATTERNS[1:],
        *_TERMINAL_DIAGNOSTIC_PATTERNS[1:],
        *_TOOL_API_DIAGNOSTIC_PATTERNS[1:],
        *_QA_SEARCH_DIAGNOSTIC_PATTERNS[1:],
        *_INTERACTIVE_DIAGNOSTIC_PATTERNS[1:],
    ),
    symbol_patterns=(
        *_CODE_SYMBOL_PATTERNS,
        *_TOOL_API_SYMBOL_PATTERNS,
        *_TERMINAL_SYMBOL_PATTERNS,
        *_QA_SEARCH_SYMBOL_PATTERNS,
    ),
    default_stagnation_ratio=0.08,
    max_residual_novel=0.25,
    max_residual_known=0.12,
)
_PROFILES["general"] = _GENERAL_PROFILE

_ALIASES: dict[str, str] = {
    "terminalbench": "terminal_bench",
    "terminal-bench": "terminal_bench",
    "swebench": "swe_bench",
    "swe-bench": "swe_bench",
    "swe_bench_verified": "swe_bench",
    "swe-bench-verified": "swe_bench",
    "swebench_pro": "swe_bench_pro",
    "swe-bench-pro": "swe_bench_pro",
    "twowiki": "musique",
    "twowiki_multihopqa": "musique",
    "deepsearchqa": "searchqa",
    "tau2_retail": "tau2",
    "tau2-retail": "tau2",
    "workbench": "appworld",
}


def normalize_benchmark_name(name: str | None) -> str:
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return _ALIASES.get(cleaned, cleaned)


def register_domain_profile(profile: DomainProfile) -> None:
    """Register or override a benchmark DomainProfile at runtime."""
    key = normalize_benchmark_name(profile.benchmark)
    _PROFILES[key] = profile


def list_domain_profiles() -> tuple[str, ...]:
    return tuple(sorted(_PROFILES))


def infer_benchmark_name(
    task_id: str = "",
    explicit_benchmark: str | None = None,
) -> str:
    """Infer benchmark name from explicit override, env var, or task_id prefix."""
    for candidate in (explicit_benchmark, os.environ.get("METACORSI_BENCHMARK")):
        norm = normalize_benchmark_name(candidate)
        if norm:
            return norm
    lower = task_id.strip().lower()
    if lower.startswith("datacurve/"):
        return "deepswe"
    for prefix in sorted(_PROFILES):
        if prefix == "general":
            continue
        if lower.startswith(f"{prefix}:") or lower.startswith(f"{prefix}/") or lower.startswith(f"{prefix}."):
            return prefix
    for alias, target in _ALIASES.items():
        if lower.startswith(f"{alias}:") or lower.startswith(f"{alias}/") or lower.startswith(f"{alias}."):
            return target
    # Default to deepswe for backward compatibility with existing DeepSWE task IDs.
    return "deepswe"


def get_domain_profile(benchmark: str | None = None) -> DomainProfile:
    norm = normalize_benchmark_name(benchmark)
    if norm in _PROFILES:
        return _PROFILES[norm]
    return _GENERAL_PROFILE


def extract_error_signature(text: str) -> str:
    """Extract a compact normalized failure signature for stagnation/progress delta tracking."""
    if not text or not text.strip():
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    error_lines = [
        line
        for line in lines
        if re.search(
            r"(?:Error|Exception|FAILED|FAIL:|assert|panic:|status_code|4\d\d|5\d\d|"
            r"no results|Nothing happens|Invalid action|Permission denied|command not found)",
            line,
            re.I,
        )
    ]
    sample = " | ".join(error_lines[-3:]) if error_lines else ""
    if not sample:
        return ""
    # Normalize transient memory addresses / timestamps / line numbers so identical
    # repeated failures hash identically while genuinely new failures differ.
    normalized = re.sub(r"0x[0-9a-fA-F]+", "<addr>", sample)
    normalized = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\S*", "<ts>", normalized)
    normalized = re.sub(r"\bline\s+\d+\b", "line <line>", normalized, flags=re.I)
    normalized = re.sub(r"(?<=:)\d+(?=(?::|\s|$))", "<line>", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()[:240]
    return normalized


def budget_stagnation_threshold(
    max_steps: int | None,
    *,
    ratio: float = 0.08,
    default: int = 2,
    max_cap: int | None = None,
) -> int:
    """Normalize stagnation threshold to step budget (e.g., 8% of budget, clamped to [1, cap])."""
    cap = 4 if max_cap is None else max(1, int(max_cap))
    if max_steps is None or max_steps <= 0:
        return max(1, min(cap, int(default)))
    return max(1, min(cap, int(round(max_steps * ratio))))


__all__ = [
    "DomainProfile",
    "budget_stagnation_threshold",
    "extract_error_signature",
    "get_domain_profile",
    "infer_benchmark_name",
    "list_domain_profiles",
    "normalize_benchmark_name",
    "register_domain_profile",
]
