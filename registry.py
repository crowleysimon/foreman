"""The family's apps, in one file.

Before this, the app list was derived from run bundles on disk, so an app with
no bundle was invisible to the Queue and to dispatch -- two of eight apps, in
practice. Adding an app is now one entry. Absent is an empty registry; an
unparseable file raises, per the strict-read contract.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import appstate

CONFIG_PATH: Path = appstate.data_path("foreman.json")
DEV_DIR = Path.home() / "Development"
DEBUG_SUFFIX = ".debug"
DEFAULT_MODEL = "deepseek/deepseek-v4-pro"   # tool-capable; measured in the spike
DEFAULT_SUMMARY_MODEL = "deepseek-flash"     # the summaries module's default
DEFAULT_FREE_POOL_PROVIDERS = ("opencode", "opencode-go")
FREE_POOL_MODES = ("auto", "manual")


def debug_package(pkg: str) -> str:
    """The side-by-side debug copy's package: the release package + `.debug`."""
    return pkg + DEBUG_SUFFIX


def _model_ref(value: str) -> dict | None:
    """`provider/model#variant` -> the Model.Ref the service takes."""
    if not value or "/" not in value:
        return None
    ref, _, variant = value.partition("#")
    provider, _, model_id = ref.partition("/")
    if not provider or not model_id:
        return None
    out = {"providerID": provider, "id": model_id}
    if variant:
        out["variant"] = variant
    return out


def parse_model(value: object) -> dict:
    """A config string as the Model.Ref, or ValueError naming the shape."""
    ref = _model_ref(value) if isinstance(value, str) else None
    if ref is None:
        raise ValueError(
            f"model must be provider/model[#variant], found {value!r}")
    return ref


def format_model(ref: dict | None) -> str:
    """The Model.Ref back as the config string, `provider/model#variant`."""
    if not ref:
        return ""
    provider = str(ref.get("providerID") or "")
    model_id = str(ref.get("id") or "")
    if not provider or not model_id:
        return ""
    out = f"{provider}/{model_id}"
    variant = str(ref.get("variant") or "")
    return f"{out}#{variant}" if variant else out


def save_model(value: str, path: Path | None = None) -> dict:
    """Persist one validated model ref, preserving every other config key."""
    ref = parse_model(value)
    path = path or CONFIG_PATH
    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(path, {}, want=dict)
        raw["model"] = value
        appstate.write_json(path, raw)
    return ref


def save_reviewer_model(value: str | None, path: Path | None = None) -> dict | None:
    """Persist an optional reviewer model ref (empty/None clears to executor default)."""
    path = path or CONFIG_PATH
    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(path, {}, want=dict)
        if value is None or (isinstance(value, str) and not value.strip()):
            raw.pop("reviewer_model", None)
            appstate.write_json(path, raw)
            return None
        ref = parse_model(value)
        raw["reviewer_model"] = value
        appstate.write_json(path, raw)
        return ref


def save_classifier_model(value: str | None, path: Path | None = None) -> dict | None:
    """Persist an optional fast classifier/triage model ref (empty/None clears)."""
    path = path or CONFIG_PATH
    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(path, {}, want=dict)
        if value is None or (isinstance(value, str) and not value.strip()):
            raw.pop("classifier_model", None)
            appstate.write_json(path, raw)
            return None
        ref = parse_model(value)
        raw["classifier_model"] = value
        appstate.write_json(path, raw)
        return ref


def save_free_pool(values: list[str] | tuple[str, ...] | None,
                   path: Path | None = None) -> tuple[dict, ...]:
    """Persist an ordered list of free model refs (empty/None clears the pool)."""
    path = path or CONFIG_PATH
    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(path, {}, want=dict)
        if values is None or len(values) == 0:
            raw.pop("free_pool", None)
            appstate.write_json(path, raw)
            return ()
        if not isinstance(values, (list, tuple)):
            raise ValueError(f"free_pool must be a list of strings, found {type(values).__name__}")
        refs: list[dict] = []
        formatted: list[str] = []
        seen: set[str] = set()
        for item in values:
            ref = parse_model(item)
            key = format_model(ref)
            if key not in seen:
                seen.add(key)
                refs.append(ref)
                formatted.append(key)
        raw["free_pool"] = formatted
        appstate.write_json(path, raw)
        return tuple(refs)


def save_free_pool_settings(
    *,
    mode: str | None = None,
    providers: list[str] | tuple[str, ...] | None = None,
    exclude: list[str] | tuple[str, ...] | None = None,
    path: Path | None = None,
) -> dict:
    """Persist free-pool discovery settings (`free_pool_mode`, `free_pool_providers`, `free_pool_exclude`)."""
    path = path or CONFIG_PATH
    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(path, {}, want=dict)
        if mode is not None:
            m = str(mode).strip().lower()
            if m not in FREE_POOL_MODES:
                raise ValueError(f"free_pool_mode must be one of {FREE_POOL_MODES}, found {mode!r}")
            raw["free_pool_mode"] = m
        if providers is not None:
            if not isinstance(providers, (list, tuple)):
                raise ValueError("free_pool_providers must be a list of provider IDs")
            cleaned_p: list[str] = []
            seen_p: set[str] = set()
            for item in providers:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"invalid provider id: {item!r}")
                pid = item.strip()
                if pid not in seen_p:
                    seen_p.add(pid)
                    cleaned_p.append(pid)
            raw["free_pool_providers"] = cleaned_p
        if exclude is not None:
            if not isinstance(exclude, (list, tuple)):
                raise ValueError("free_pool_exclude must be a list of model strings")
            cleaned_e: list[str] = []
            seen_e: set[str] = set()
            for item in exclude:
                key = format_model(parse_model(item))
                if key not in seen_e:
                    seen_e.add(key)
                    cleaned_e.append(key)
            raw["free_pool_exclude"] = cleaned_e
        appstate.write_json(path, raw)
        return {
            "free_pool_mode": raw.get("free_pool_mode", "auto"),
            "free_pool_providers": raw.get("free_pool_providers", list(DEFAULT_FREE_POOL_PROVIDERS)),
            "free_pool_exclude": raw.get("free_pool_exclude", []),
        }


@dataclass(frozen=True)
class App:
    name: str
    path: Path
    package: str = ""
    activity: str = ""
    serial: str = ""
    auto_land: bool | None = None
    auto_answer: bool | None = None


@dataclass(frozen=True)
class Registry:
    apps: dict[str, App]
    max_concurrent: int = 2
    model: dict | None = None
    reviewer_model: dict | None = None
    classifier_model: dict | None = None
    summary_model: str = DEFAULT_SUMMARY_MODEL
    auto_land: bool = True
    auto_answer: bool = True
    free_pool: tuple[dict, ...] = ()
    free_pool_mode: str = "auto"
    free_pool_providers: tuple[str, ...] = DEFAULT_FREE_POOL_PROVIDERS
    free_pool_exclude: tuple[str, ...] = ()
    # Free models are good at read-only critique but unreliable at writing a
    # red-green proof, so free *dispatch* is opt-in. Critique/summary/auto-
    # answer still use the pool regardless.
    free_dispatch: bool = False

    def effective_reviewer_model(self) -> dict | None:
        """Reviewer model if configured, else fall back to executor `model`."""
        return self.reviewer_model if self.reviewer_model is not None else self.model

    def effective_classifier_model(self) -> dict | None:
        """Fast classifier/triage model if explicitly configured, else None."""
        return self.classifier_model

    def has_free_pool(self) -> bool:
        import model_pool
        return bool(model_pool.effective_free_pool(self))

    def path(self, name: str) -> Path:
        try:
            return self.apps[name].path
        except KeyError:
            raise ValueError(f"registry: no app named {name!r}") from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.apps))

    def auto_land_for(self, name: str) -> bool:
        app = self.apps.get(name)
        if app is not None and app.auto_land is not None:
            return app.auto_land
        return self.auto_land

    def auto_answer_for(self, name: str) -> bool:
        app = self.apps.get(name)
        if app is not None and app.auto_answer is not None:
            return app.auto_answer
        return self.auto_answer


def load(path: Path | None = None) -> Registry:
    path = path or CONFIG_PATH
    raw = appstate.read_json(path, {}, want=dict)
    apps_raw = raw.get("apps")
    if apps_raw is None:
        apps_raw = {}
    if not isinstance(apps_raw, dict):
        raise ValueError(
            f"{path}: apps must be an object, found "
            f"{type(apps_raw).__name__}")
    apps = {}
    for name, entry in apps_raw.items():
        if entry is not None and not isinstance(entry, dict):
            raise ValueError(
                f"{path}: app {name!r} must be an object, found "
                f"{type(entry).__name__}")
        entry = entry or {}
        p = entry.get("path")
        if p is not None and not isinstance(p, str):
            raise ValueError(
                f"{path}: app {name!r} path must be a string, found "
                f"{type(p).__name__}")
        app_auto = entry.get("auto_land")
        if app_auto is not None and not isinstance(app_auto, bool):
            raise ValueError(
                f"{path}: app {name!r} auto_land must be a boolean, found "
                f"{type(app_auto).__name__}")
        app_auto_ans = entry.get("auto_answer")
        if app_auto_ans is not None and not isinstance(app_auto_ans, bool):
            raise ValueError(
                f"{path}: app {name!r} auto_answer must be a boolean, found "
                f"{type(app_auto_ans).__name__}")
        apps[name] = App(
            name=name,
            path=Path(p).expanduser() if p else DEV_DIR / name,
            package=entry.get("package", ""),
            activity=entry.get("activity", ""),
            serial=entry.get("serial", ""),
            auto_land=app_auto,
            auto_answer=app_auto_ans,
        )
    auto_land_raw = raw.get("auto_land", True)
    if not isinstance(auto_land_raw, bool):
        raise ValueError(
            f"{path}: auto_land must be a boolean, found "
            f"{type(auto_land_raw).__name__}")
    auto_answer_raw = raw.get("auto_answer", True)
    if not isinstance(auto_answer_raw, bool):
        raise ValueError(
            f"{path}: auto_answer must be a boolean, found "
            f"{type(auto_answer_raw).__name__}")
    cap = raw.get("max_concurrent", 2)
    if isinstance(cap, bool) or not isinstance(cap, int):
        raise ValueError(
            f"{path}: max_concurrent must be an integer, found "
            f"{type(cap).__name__}")
    model_raw = raw.get("model", DEFAULT_MODEL)
    if model_raw is not None and not isinstance(model_raw, str):
        raise ValueError(
            f"{path}: model must be a string, found {type(model_raw).__name__}")
    model = _model_ref(model_raw)
    reviewer_raw = raw.get("reviewer_model")
    if reviewer_raw is not None and not isinstance(reviewer_raw, str):
        raise ValueError(
            f"{path}: reviewer_model must be a string, found "
            f"{type(reviewer_raw).__name__}")
    reviewer_model = _model_ref(reviewer_raw) if reviewer_raw else None
    classifier_raw = raw.get("classifier_model")
    if classifier_raw is not None and not isinstance(classifier_raw, str):
        raise ValueError(
            f"{path}: classifier_model must be a string, found "
            f"{type(classifier_raw).__name__}")
    classifier_model = _model_ref(classifier_raw) if classifier_raw else None
    summary_raw = raw.get("summary_model", DEFAULT_SUMMARY_MODEL)
    if summary_raw is None:
        summary_raw = DEFAULT_SUMMARY_MODEL
    if not isinstance(summary_raw, str):
        raise ValueError(
            f"{path}: summary_model must be a string, found "
            f"{type(summary_raw).__name__}")
    summary_model = summary_raw.strip() or DEFAULT_SUMMARY_MODEL
    free_pool_raw = raw.get("free_pool")
    free_pool: tuple[dict, ...] = ()
    if free_pool_raw is not None:
        if not isinstance(free_pool_raw, list):
            raise ValueError(
                f"{path}: free_pool must be a list of model strings, found "
                f"{type(free_pool_raw).__name__}")
        refs: list[dict] = []
        seen_free: set[str] = set()
        for idx, item in enumerate(free_pool_raw):
            if not isinstance(item, str):
                raise ValueError(
                    f"{path}: free_pool[{idx}] must be a string, found "
                    f"{type(item).__name__}")
            ref = parse_model(item)
            key = format_model(ref)
            if key not in seen_free:
                seen_free.add(key)
                refs.append(ref)
        free_pool = tuple(refs)

    mode_raw = raw.get("free_pool_mode", "auto")
    if not isinstance(mode_raw, str) or mode_raw.strip().lower() not in FREE_POOL_MODES:
        raise ValueError(
            f"{path}: free_pool_mode must be one of {FREE_POOL_MODES}, found {mode_raw!r}")
    free_pool_mode = mode_raw.strip().lower()

    prov_raw = raw.get("free_pool_providers")
    if prov_raw is None:
        free_pool_providers = DEFAULT_FREE_POOL_PROVIDERS
    else:
        if not isinstance(prov_raw, list):
            raise ValueError(
                f"{path}: free_pool_providers must be a list of strings, found "
                f"{type(prov_raw).__name__}")
        provs: list[str] = []
        for idx, item in enumerate(prov_raw):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"{path}: free_pool_providers[{idx}] must be a non-empty string")
            pid = item.strip()
            if pid not in provs:
                provs.append(pid)
        free_pool_providers = tuple(provs)

    excl_raw = raw.get("free_pool_exclude")
    free_pool_exclude: tuple[str, ...] = ()
    if excl_raw is not None:
        if not isinstance(excl_raw, list):
            raise ValueError(
                f"{path}: free_pool_exclude must be a list of model strings, found "
                f"{type(excl_raw).__name__}")
        excls: list[str] = []
        seen_excl: set[str] = set()
        for idx, item in enumerate(excl_raw):
            if not isinstance(item, str):
                raise ValueError(
                    f"{path}: free_pool_exclude[{idx}] must be a string, found "
                    f"{type(item).__name__}")
            key = format_model(parse_model(item))
            if key not in seen_excl:
                seen_excl.add(key)
                excls.append(key)
        free_pool_exclude = tuple(excls)

    free_dispatch_raw = raw.get("free_dispatch", False)
    if not isinstance(free_dispatch_raw, bool):
        raise ValueError(
            f"{path}: free_dispatch must be a boolean, found "
            f"{type(free_dispatch_raw).__name__}")
    free_dispatch = free_dispatch_raw

    return Registry(apps=apps, max_concurrent=int(cap), model=model,
                    reviewer_model=reviewer_model,
                    classifier_model=classifier_model,
                    summary_model=summary_model, auto_land=auto_land_raw,
                    auto_answer=auto_answer_raw, free_pool=free_pool,
                    free_pool_mode=free_pool_mode,
                    free_pool_providers=free_pool_providers,
                    free_pool_exclude=free_pool_exclude,
                    free_dispatch=free_dispatch)
