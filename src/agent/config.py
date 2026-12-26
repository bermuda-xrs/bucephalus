from __future__ import annotations

import codecs
import os
import re
from pathlib import Path
from typing import Any, Literal, get_args

import yaml
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator, model_validator

from .github.policy import GithubPolicy
from .shown import clean


SMALL_FILL_RATIO = 0.5
PLAN_KINDS = frozenset({"claude_cli", "copilot", "grok_cli"})
FREE_KINDS = frozenset({"ollama", "mock"})
KEY_NAMES = {"anthropic": "ANTHROPIC_API_KEY"}  # the key that a kind reads when its backend names none
MECHANISMS = ("compact_prompt", "evidence_pins", "stuck_patterns", "escape_check",
            "code_out_of_json", "progress_file", "evaluator_pass", "send_tool_list", "edit_first", "compute_first",
            "write_diff", "repeat_note", "calc_tool")


class _Section(BaseModel):
    # a misspelled key would be dropped in silence; its NAME is kept to be reported, never its value (it may be a key)
    _unknown: list[str] = PrivateAttr(default_factory=list)

    @model_validator(mode="wrap")
    @classmethod
    def _note_unknown(cls, data, handler):
        data = {} if data is None else cls._fold(data)
        if isinstance(data, dict):  # `limits:` with nothing under it is None in YAML and means the defaults
            data = {k: v for k, v in data.items() if not (v is None and cls._has_default(k))}
        unknown = [k for k in data if k not in cls.model_fields] if isinstance(data, dict) else []
        m = handler({k: v for k, v in data.items() if k not in unknown} if unknown else data)
        m._unknown = [str(k) for k in unknown]
        return m

    @classmethod
    def _has_default(cls, name) -> bool:
        f = cls.model_fields.get(name)
        return f is not None and not f.is_required() and type(None) not in get_args(f.annotation)

    @classmethod
    def _fold(cls, data):
        return data


def ignored_keys(m: BaseModel, path: str = "") -> list[str]:
    out = [path + k for k in getattr(m, "_unknown", [])]
    for name in type(m).model_fields:
        v = getattr(m, name)
        items = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else [(None, v)]
        for key, x in items:
            if isinstance(x, BaseModel):
                out += ignored_keys(x, f"{path}{name}." + ("" if key is None else f"{key}."))
    return out


class ClaudeCliOptions(_Section):
    command: str | list[str] | None = None
    config_dir: str | None = None
    claude_telemetry: bool = False
    read_idle_s: float = 180.0


class GrokCliOptions(_Section):
    command: str | list[str] | None = None
    grok_home: str | None = None
    grok_telemetry: bool = False
    read_idle_s: float = 180.0


CLI_OPTIONS: dict[str, type[_Section]] = {"claude_cli": ClaudeCliOptions, "grok_cli": GrokCliOptions}
CLI_KINDS = frozenset(CLI_OPTIONS)


class BackendConfig(_Section):
    kind: Literal["anthropic", "ollama", "openai", "mock", "claude_cli", "copilot", "grok_cli"]
    model: str
    endpoint: str | None = None
    base_url: str | None = None
    model_server: Literal["ollama"] | None = None
    api_key_env: str | None = None
    auth: Literal["siwc"] | None = None
    api_mode: Literal["chat_completions", "responses"] = "chat_completions"
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    reports_prompt_cache: bool = False
    input_cost_per_mtok: float = 0.0
    output_cost_per_mtok: float = 0.0
    cache_read_per_mtok: float = 0.0
    cache_write_per_mtok: float = 0.0
    context_window: int = 200000
    usable_context_window: int | None = None
    trust_tier: Literal["cloud", "local"] = "cloud"
    thinking: Literal["adaptive", "disabled"] = "adaptive"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_output_tokens: int = 4096
    accepts_temperature: bool = True
    action_protocol: Literal["json", "tags"] = "json"
    keep_alive: str = "30m"
    tool_profile: Literal["full", "patch", "small"] = "full"
    read_first: bool | None = None
    read_all_pages: bool | None = None
    reasoning_field: bool = False
    carry_field: bool | None = None
    code_out_of_json: bool = False
    tool_call_mode: Literal["constrained", "native"] = "constrained"
    tool_names: Literal["internal", "familiar"] = "internal"
    compact_prompt: bool | None = None
    evidence_pins: bool | None = None
    progress_file: bool = False
    context_fill_ratio: float | None = None
    stuck_patterns: bool | None = None
    evaluator_pass: bool = False
    edit_format: Literal["default", "hashline"] | None = None
    send_tool_list: bool = False
    escape_check: bool | None = None
    edit_first: bool | None = None
    compute_first: bool = False
    write_diff: bool = False
    repeat_note: bool = False
    calc_tool: bool = False
    observation_tokens: int | None = None
    assumed_tokens_per_sec: float = 5.0
    claude_cli: ClaudeCliOptions | None = None
    grok_cli: GrokCliOptions | None = None

    @classmethod
    def _fold(cls, data):
        kind = data.get("kind") if isinstance(data, dict) else None
        if not isinstance(kind, str) or kind not in CLI_KINDS:
            return data
        if kind == "grok_cli":
            data = {"model": "auto", **data}
        flat = {k: data[k] for k in CLI_OPTIONS[kind].model_fields if k in data}
        nested = data.get(kind) or {}
        if isinstance(nested, BaseModel):
            nested = nested.model_dump(exclude_unset=True)
        if not isinstance(nested, dict):
            return data
        return {**{k: v for k, v in data.items() if k not in flat}, kind: {**flat, **nested}}

    @model_validator(mode="after")
    def _coherent(self):
        if self.auth == "siwc" and (self.api_mode != "responses" or self.api_key_env):
            raise ValueError("auth: siwc needs api_mode: responses and no api_key_env")
        for k in CLI_OPTIONS:
            if getattr(self, k) is not None and self.kind != k:
                raise ValueError(f"{k}: settings belong to kind: {k}, not kind: {self.kind}")
        return self

    @property
    def billing(self) -> Literal["plan", "api"]:
        return "plan" if self.kind in PLAN_KINDS or self.auth == "siwc" else "api"

    @property
    def key_name(self) -> str | None:
        return self.api_key_env or KEY_NAMES.get(self.kind)

    @property
    def bills_per_token(self) -> bool:
        return self.billing == "api" and self.trust_tier != "local" and self.kind not in FREE_KINDS

    @property
    def budgeted_window(self) -> int:
        return self.usable_context_window or self.context_window

    @property
    def resolved_base_url(self) -> str:
        url = self.base_url or self.endpoint or ("https://api.openai.com/v1" if self.auth == "siwc" else None)
        if not url:
            raise ValueError(
                f"backend kind={self.kind!r} model={self.model!r} needs a "
                "base_url (or endpoint) — there is no default for an "
                "OpenAI-compatible server"
            )
        return url.rstrip("/")

    @property
    def inline_observation_tokens(self) -> int:
        if self.observation_tokens is not None:
            return self.observation_tokens
        return int(self.budgeted_window * 0.4)

    @property
    def requires_observation(self) -> bool:
        return self.tool_profile == "small" if self.read_first is None else self.read_first

    def on(self, name: str) -> bool:
        v = getattr(self, name)
        return self.tool_profile == "small" if v is None else bool(v)

    @property
    def edit_style(self) -> str:
        return self.edit_format or ("hashline" if self.tool_profile == "small" else "default")

    @property
    def fill_ratio(self) -> float | None:
        if self.context_fill_ratio is not None:
            return self.context_fill_ratio
        return SMALL_FILL_RATIO if self.tool_profile == "small" else None

    def resolved(self) -> dict:
        return {**{n: self.on(n) for n in MECHANISMS}, "reasoning_field": self.requires_thought,
                "carry_field": self.requires_carry, "edit_format": self.edit_style, "context_fill_ratio": self.fill_ratio}

    @property
    def requires_thought(self) -> bool:
        return self.reasoning_field

    @property
    def requires_carry(self) -> bool:
        return self.tool_profile == "small" if self.carry_field is None else self.carry_field

    @property
    def requires_all_pages(self) -> bool:
        return self.tool_profile == "small" if self.read_all_pages is None else self.read_all_pages

    @property
    def needs_action_envelope(self) -> bool:
        return self.trust_tier == "local"


class Limits(_Section):
    context_fill_ratio: float = 0.28
    default_task_budget_usd: float = 0.50
    default_task_budget_seconds: int = 600
    channel_task_budget_usd: float = Field(0.50, ge=0)
    channel_task_budget_seconds: int = Field(600, ge=1)
    max_steps: int = 24
    delegation_min_isolated_tokens: int = 1000
    max_parallel_tools: int = 4
    board_lease_seconds: int = 900
    board_workers: int = 1
    max_retries: int = Field(3, ge=0)

    @model_validator(mode="after")
    def _free_stays_free(self):
        # a config written before this setting, whose budget of 0 allows only free models, must not start to pay
        if self.default_task_budget_usd == 0 and "channel_task_budget_usd" not in self.model_fields_set:
            self.channel_task_budget_usd = 0.0
        return self


class GateConfig(_Section):
    min_paired_trials: int = 30
    min_lift_pp: float = 5.0
    max_p_value: float = 0.05
    min_discordant_pairs: int = 10


class HookConfig(_Section):
    argv: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    timeout_s: int = 10


class HooksConfig(_Section):
    pre_tool: list[HookConfig] = Field(default_factory=list)
    post_tool: list[HookConfig] = Field(default_factory=list)
    stop: list[HookConfig] = Field(default_factory=list)


class McpServerConfig(_Section):
    argv: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    read_only: list[str] = Field(default_factory=list)
    strict_paths: bool | None = None
    path_args: dict[str, list[str]] = Field(default_factory=dict)
    timeout_s: int = 30
    start_timeout_s: int = 20


class MechanismsConfig(_Section):
    compaction: bool = True
    semantic_cache: bool = True
    prefix_stability: bool = True
    code_as_action: bool = True
    diagnostics: bool = True
    verify_before_stop: bool = True
    constrained_calls: bool = True
    stuck_detection: bool = True
    shadow_checkpoints: bool = True
    agents_md: bool = True

    def ablated(self) -> list[str]:
        return sorted(k for k in type(self).model_fields if not getattr(self, k))


class AutonomyConfig(_Section):
    plan_required: bool = True
    auto_review: bool = True
    auto_review_backend: str = "review"
    auto_review_policy: str = "./policy.md"
    deviation_tolerance: float = 0.25
    human_only_tiers: list[str] = Field(default_factory=lambda: ["trusted"])
    approve_scoped_writes: bool = False
    judge: bool = False


class TelegramConfig(_Section):
    enabled: bool = False
    allowed_senders: list[str] = Field(default_factory=list)
    token_env: str = "BUCEPHALUS_TELEGRAM_TOKEN"
    poll_timeout_s: int = 25
    max_queue: int = 10
    artifact_scope: list[str] = Field(default_factory=lambda: ["work"])


class ChannelConfig(_Section):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)


class GithubNotifyConfig(_Section):
    strangers: bool = True


class GithubConfig(_Section):
    mode: Literal["auto", "manual", "plan"] = "auto"
    merge: Literal["never", "ask", "when-green"] = "when-green"
    bot: str = ""
    me: str = ""
    label: str = "bucephalus"
    scope: str = "."
    poll_interval_s: int = 60
    check_interval_s: int = 30
    check_timeout_s: int = 7200
    repair_rounds: int = Field(3, ge=1)
    repair_checks: list[str] = Field(default_factory=lambda: ["python", "-m", "pytest", "-q"])
    repair_timeout_s: int = Field(1800, ge=1)
    app_id: int | None = None
    installation_id: int | None = None
    notify: GithubNotifyConfig = Field(default_factory=GithubNotifyConfig)

    @property
    def policy(self) -> GithubPolicy:
        return GithubPolicy(mode=self.mode, merge=self.merge, app_id=self.app_id, installation_id=self.installation_id)


class SandboxConfig(_Section):
    tests_may_start_programs: bool = False


class UIConfig(_Section):
    theme: str = "./themes/default.toml"
    banner_art: str = "./assets/banner.ans"
    background_image: str | None = None


class CostConfig(_Section):
    run_budget_usd: float = 100.0
    on_plan_limit: str = "ask"

    @field_validator("on_plan_limit")
    @classmethod
    def _policy(cls, p: str) -> str:
        if p != "ask" and not re.fullmatch(r"auto:(api|local):.+", p):
            raise ValueError(f"cost.on_plan_limit={p!r}: use ask, auto:api:<backend> or auto:local:<backend>")
        return p

    @property
    def switch_to(self) -> str | None:
        return None if self.on_plan_limit == "ask" else self.on_plan_limit.split(":", 2)[2]

    @property
    def switch_tier(self) -> str | None:
        return None if self.on_plan_limit == "ask" else self.on_plan_limit.split(":", 2)[1]


def _default_backends() -> dict[str, BackendConfig]:
    both = {"kind": "anthropic", "reports_prompt_cache": True, "context_window": 1000000, "accepts_temperature": False}
    return {"cloud": BackendConfig(model="opus", max_output_tokens=16000, **both),
            "review": BackendConfig(model="sonnet", max_output_tokens=2048, effort="low", **both)}


class Config(_Section):
    profile: Literal["local", "mixed"] = "mixed"
    db_path: str = "./agent.db"
    anchor_path: str = "./anchor/chain.anchor"
    skills_path: str = "./skills_store"
    backends: dict[str, BackendConfig] = Field(default_factory=_default_backends)
    active_local_tier: str | None = "local"
    limits: Limits = Field(default_factory=Limits)
    local_allowlist: list[str] = Field(default_factory=list)
    laptop_allowlist: list[str] = Field(default_factory=list)
    compress_observations_over_tokens: int = 1200
    gate: GateConfig = Field(default_factory=GateConfig)
    mechanisms: MechanismsConfig = Field(default_factory=MechanismsConfig)
    hooks: HooksConfig = Field(default_factory=HooksConfig)
    mcp_servers: dict[str, McpServerConfig] = Field(default_factory=dict)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    ui: UIConfig = Field(default_factory=UIConfig)
    channels: ChannelConfig = Field(default_factory=ChannelConfig)
    github: GithubConfig = Field(default_factory=GithubConfig)
    cost: CostConfig = Field(default_factory=CostConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    isolate_retrieval: bool | None = None
    compaction_probe_step: int | None = None
    grader_held_out: bool = False
    root: str = Field(".", validate_default=True)
    state_dir: str = ""
    source_path: str = ""
    long_files: Literal["pages", "elide", "whole"] = "pages"
    git_mode: bool = False
    display_name: str = ""
    profile_provenance: dict[str, Any] = Field(default_factory=dict)

    @field_validator("root")
    @classmethod
    def _absolute_root(cls, v: str) -> str:
        return os.path.abspath(v)  # a relative root doubles itself in the scope check: glob finds nothing

    @model_validator(mode="after")
    def _watched(self) -> "Config":
        from . import keystore

        keystore.watch(self)
        return self

    def resolve(self, relative: str) -> Path:
        p = Path(relative)
        return p if p.is_absolute() else (Path(self.root) / p).resolve()

    def resolve_state(self, relative: str) -> Path:
        p = Path(relative)
        return p if p.is_absolute() else (Path(self.state_dir or self.root) / p).resolve()

    def validate_autonomy(self) -> None:
        name = self.autonomy.auto_review_backend
        if self.autonomy.auto_review and name not in self.backends:
            raise ValueError(
                f"autonomy.auto_review_backend={name!r} is not a configured backend"
            )


LONG_FILES = ("pages", "elide", "whole")
WHOLE_FILL_RATIO = 0.75


def fill_ratio(cfg, ctx=None) -> float:
    b = ctx.backends.get("cloud") if ctx is not None else None
    own = b.cfg.fill_ratio if b is not None else (cfg.backends["cloud"].fill_ratio
                                                         if "cloud" in cfg.backends else None)
    r = own if own is not None else cfg.limits.context_fill_ratio
    return max(r, WHOLE_FILL_RATIO) if cfg.long_files == "whole" else r


class _Loader(yaml.SafeLoader):
    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep)
        except (ValueError, OverflowError):  # a date or a number that does not exist
            raise yaml.constructor.ConstructorError(None, None, None, node.start_mark) from None


def read_yaml(path: Path) -> dict[str, Any]:
    # the parser's own message quotes the broken line, and that line can hold a password
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), _Loader)  # noqa: S506  (a SafeLoader)
    except UnicodeDecodeError as e:
        line = e.object.count(b"\n", 0, e.start) + 1
        raise ValueError(f"the config file {path} is not valid: line {line} is not UTF-8 text; save it as UTF-8") from None
    except yaml.YAMLError as e:
        at = [m.line + 1 for m in (getattr(e, "context_mark", None), getattr(e, "problem_mark", None)) if m]
        where = f"line {at[-1]}" if at else "a character in it"
        since = f", in a part that begins at line {at[0]}" if at and at[0] != at[-1] else ""
        raise ValueError(f"the config file {path} is not valid: {where} cannot be read{since}. "
                         "Check the quotes, colons and indentation there") from None
    except RecursionError:
        raise ValueError(f"the config file {path} is not valid: it is nested too deeply") from None
    if raw is not None and not isinstance(raw, dict):
        raise ValueError(f"the config file {path} is not valid: from line 1 on it must hold settings, written as `name: value`")
    return raw or {}


def load_config(path: str | Path = "config.yaml",
                profile: str | None = None) -> Config:
    path = Path(path)
    raw = read_yaml(path)
    from .paths import ensure_state_dirs, state_root

    raw["root"] = str(state_root(path))
    ensure_state_dirs(raw["root"])
    raw["state_dir"] = _synced_state_dir(raw)
    raw["source_path"] = str(path.resolve())
    return config_from_raw(raw, profile)


def config_from_raw(raw: dict, profile: str | None = None) -> Config:
    if profile is not None:
        raw["profile"] = profile
    try:
        cfg = Config.model_validate(raw)
    except ValidationError as e:  # its own text repeats the values, and an address can hold a password
        raise ValueError("the config is not valid:\n" + "\n".join(
            f"  {'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors(include_input=False, include_url=False))) from None
    cfg.validate_autonomy()
    from .plan_limit import validate

    validate(cfg)
    ignored = ignored_keys(cfg)
    if ignored:
        import sys

        print(clean(f"bucephalus: these config keys are not settings and were ignored: {', '.join(ignored)}"), file=sys.stderr)

    from .profiles import enforce

    cfg.profile_provenance = enforce(cfg, cfg.profile)
    cfg.profile_provenance["mechanisms"] = cfg.mechanisms.model_dump()
    cfg.profile_provenance["ablated"] = cfg.mechanisms.ablated()
    cfg.profile_provenance["long_files"] = cfg.long_files
    cfg.profile_provenance["ignored_keys"] = ignored
    cfg.profile_provenance["compaction_boundary"] = (
        f"SYNTHETIC: forced at step {cfg.compaction_probe_step}, whatever the "
        "real context fill. Measures what compaction costs when it fires, and "
        "says nothing about how often it fires - see FINDINGS 1.32"
        if cfg.compaction_probe_step is not None else "real: the fill ratio")
    return cfg


def _synced_state_dir(raw: dict) -> str:
    import sys

    from .paths import checkout_root, checkout_state_dir, sync_root

    root = Path(raw["root"])
    if os.environ.get("BUCEPHALUS_DATA_DIR") or checkout_root(root) != root.resolve():
        return ""
    synced = sync_root(root)
    if synced is None:
        return ""
    state = checkout_state_dir(root)
    if not state.exists():
        state.mkdir(parents=True)
        (state / "runs").mkdir()
        old = [str(root / raw[k]) for k in ("db_path", "anchor_path")
               if raw.get(k) and isinstance(raw[k], str) and not Path(raw[k]).is_absolute() and (root / raw[k]).exists()]
        print(clean(f"bucephalus: this checkout is inside a synced folder ({synced}), so its "
              f"database, anchor and run records now live in {state} and are not "
              "uploaded." + (" Existing state was NOT moved and is still synced: "
                             + ", ".join(old) + ". Move or delete it yourself."
                             if old else "")), file=sys.stderr)
    return str(state)


def load_dotenv(path: str | Path = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    data = p.read_bytes()  # Windows tools put a mark at the start; without this it becomes part of the first name
    text = data.decode("utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = re.sub(r"^export\s+", "", line).partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
