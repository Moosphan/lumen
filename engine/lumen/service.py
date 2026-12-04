"""Authorize scopes, persist local state and revalidate previews before actions."""
import errno
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import actions, agent_events, app_cleanup, developer_caches, docker_cache, integrations, local, macmanage
from . import chromium_cache, kiro_cli, mcp_review, model_inventory, model_recovery, model_runtime, space_tree, task_closeout, trae_cli
from . import apfs_layout, disk_usage, growth, project_archive
from .fixture import create_fixture
from .scan import SYSTEM_ROOTS, _under, scan


def inside(path, root):
    return path == root or root in path.parents


def paths(values):
    if not isinstance(values, list) or any(not isinstance(p, str) or not os.path.isabs(p) for p in values):
        raise ValueError("需要绝对路径列表")
    return list(dict.fromkeys(os.path.normpath(p) for p in values))


def load_config(state):
    file = state / "workspace.json"
    if file.exists():
        return json.loads(file.read_text())
    return {"roots": [], "deep": True, "keep": [], "exclude": [], "projects": {},
            "tasks": [], "budget": 0, "usage": {}, "report": {}}


def save_config(state, config):
    fd, tmp = tempfile.mkstemp(dir=state, prefix=".workspace-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps({k: value for k, value in config.items() if not k.startswith("_")},
                                    ensure_ascii=False, separators=(",", ":")))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, state / "workspace.json")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def root_identity(path):
    p = Path(path)
    try:
        if not p.is_dir() or p.resolve() != p:
            return None
        info = p.stat()
        return [info.st_dev, info.st_ino]
    except OSError:
        return None


def active_roots(config):
    grants = config.get("root_ids", {})
    return [r for r in config["roots"] if grants.get(r) and grants[r] == root_identity(r)]


def assign_roots(config, values, state, renew=()):
    new = paths(values)
    for value in new:
        p = Path(value)
        if p == Path("/") or p.is_symlink() or inside(p.resolve(), state.resolve()):
            raise ValueError("请选择具体的工作区或应用数据目录")
    invalidated = set(config["roots"]).difference(new).union(renew)
    previous = config.get("root_ids", {})
    config["root_ids"] = {r: (previous.get(r) if r in config["roots"] and r not in renew else root_identity(r)) for r in new}
    config["roots"] = new
    # Revocation also removes any cached asset paths and scope-specific settings.
    allowed = lambda p: any(inside(Path(p), Path(r)) for r in new)
    for key in ("keep", "exclude"):
        config[key] = [p for p in config[key] if allowed(p)]
    config["tasks"] = [task for task in config["tasks"] if allowed(task["root"])]
    config["agent_observations"] = [
        item for item in config.get("agent_observations", []) if allowed(item["root"]) and
        not any(inside(Path(item["root"]), Path(root)) for root in invalidated)
    ]
    config["model_roots"] = [item for item in config.get("model_roots", []) if allowed(item["path"])]
    for t in config["tasks"]:
        if "temporary_snapshots" in t:
            t["temporary_snapshots"] = {p: snap for p, snap in t["temporary_snapshots"].items()
                                        if allowed(p) and not any(inside(Path(p), Path(r)) for r in invalidated)}
        for field in ("inputs", "outputs", "temporary"):
            t[field] = [p for p in t[field] if allowed(p)]
        if "finish_skips" in t:
            t["finish_skips"] = [item for item in t["finish_skips"] if allowed(item["path"])]
    config["projects"] = {p: a for p, a in config["projects"].items() if allowed(p)}
    config["usage"] = {p: v for p, v in config["usage"].items() if allowed(p)}
    config["report"] = {}
    config.pop("trash_preview", None)
    config.pop("hash_cache", None)
    config.pop("agent_discovery", None)


def apply_settings(config, request, state):
    if "mcp_enabled" in request:
        if not isinstance(request["mcp_enabled"], bool):
            raise ValueError("MCP 设置需要布尔值")
        config["mcp_enabled"] = request["mcp_enabled"]
        if not config["mcp_enabled"]:
            mcp_review.disable(config)
    if "local_exclude" in request:
        config["local_exclude"] = paths(request["local_exclude"])
        blocked = set(map(Path, config["local_exclude"]))
        config["agent_observations"] = [item for item in config.get("agent_observations", [])
                                        if not _under(Path(item["root"]), blocked)]
        config.pop("agent_metadata", None)
        config.pop("agent_discovery", None)
    if "roots" in request:
        assign_roots(config, request["roots"], state, request.get("renew_roots", ()))
    if "model_roots" in request:
        grants = tuple(map(Path, active_roots(config)))
        providers = (model_inventory.OLLAMA, model_inventory.HUB, model_inventory.LM_STUDIO, model_inventory.COMFY)
        values = request["model_roots"]
        if not isinstance(values, list) or len(values) > 128:
            raise ValueError("模型目录列表无效")
        model_roots = {}
        for item in values:
            if not isinstance(item, dict) or item.get("tool") not in providers:
                raise ValueError("未知的模型工具")
            path = integrations.recorded_path(item.get("path"))
            if (path is None or not any(inside(path, root) for root in grants)
                    or not root_identity(path)):
                raise ValueError("请先授权实际的模型目录")
            model_roots[str(path)] = {"path": str(path), "tool": item["tool"]}
        config["model_roots"] = list(model_roots.values())
    def require_scoped(value):
        if not any(inside(Path(value), Path(root)) for root in config["roots"]):
            raise ValueError("路径未获授权")
    for key in ("keep", "exclude"):
        if key in request:
            configured = paths(request[key])
            for value in configured:
                require_scoped(value)
            config[key] = configured
            if key == "exclude":
                blocked = set(map(Path, configured))
                config["agent_observations"] = [item for item in config.get("agent_observations", [])
                                                if not _under(Path(item["root"]), blocked)]
    if "projects" in request:
        projects = request["projects"]
        if not isinstance(projects, dict):
            raise ValueError("工程映射无效")
        for value in paths(list(projects)):
            require_scoped(value)
            if not isinstance(projects[value], list) or not all(isinstance(a, str) for a in projects[value]):
                raise ValueError("工程 Agent 列表无效")
        config["projects"] = projects
    if "automatic_rules" in request:
        rules = request["automatic_rules"]
        if not isinstance(rules, list) or any(r not in (*integrations.SAFE_RULE_IDS, integrations.TASK_TEMPORARY) for r in rules):
            raise ValueError("未知的自动清理规则")
        config["automatic_rules"] = sorted(set(rules))
    if "budget" in request:
        budget = int(request["budget"])
        if budget < 0:
            raise ValueError("预算不能为负")
        config["budget"] = budget
    if "snooze_until" in request:
        config["snooze_until"] = int(request["snooze_until"])


SNAPSHOT_FIELDS = ("dev", "ino", "size", "mtime_ns", "ctime_ns")


def register_temporaries(config, task, prior):
    # Editing other task fields cannot renew old, missing or invalidated evidence.
    snapshot = {}
    project = Path(task["root"])
    project_id = root_identity(project)
    grants = active_roots(config)
    if not project_id or not any(inside(project, Path(r)) for r in grants):
        return snapshot
    old = prior.get("temporary_snapshots", {}) if prior else {}
    for name in task["temporary"]:
        path = Path(name)
        if prior and name in prior["temporary"]:
            if name in old:
                snapshot[name] = old[name]
            continue
        if task["closed"] or project not in path.parents:
            continue
        grant = max((r for r in grants if inside(path, Path(r))), key=len, default=None)
        if not grant:
            continue
        try:
            with actions._directory(path.parent) as parent:
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                    continue
        except OSError:
            continue
        identity = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        snapshot[name] = dict(identity=identity, project_id=project_id, grant=grant,
                              grant_id=config["root_ids"][grant])
    return snapshot


def remember_task(config, request):
    root = paths([request["root"]])[0]
    if not any(inside(Path(root), Path(r)) for r in config["roots"]):
        raise ValueError("请先授权任务目录")
    agent = str(request.get("agent", "")).strip()
    if not agent:
        raise ValueError("请填写 Agent")
    task = {"root": root, "agent": agent, "closed": request.get("closed") is True}
    for field in ("inputs", "outputs", "temporary"):
        task[field] = paths(request.get(field, []))
        if any(not any(inside(Path(p), Path(r)) for r in config["roots"]) for p in task[field]):
            raise ValueError("请先授权任务引用的外部目录")
    task["id"] = str(request.get("id") or root + "|" + agent)
    prior = next((t for t in config["tasks"] if t["id"] == task["id"]), None)
    if prior and (prior["root"], prior["agent"]) != (root, agent):
        raise ValueError("任务标识对应其他工程或 Agent")
    if prior:
        for key in ("closeout_id", "finish_batch_ids", "finish_skips"):
            if key in prior:
                task[key] = prior[key]
    task["temporary_snapshots"] = register_temporaries(config, task, prior)
    config["tasks"] = [t for t in config["tasks"] if t["id"] != task["id"]] + [task]
    agents = config["projects"].setdefault(root, [])
    if agent not in agents:
        agents.append(agent)
    return task


def app_protected(config, record, report):
    bundle = Path(record["path"])
    special = set(config["keep"] + config["exclude"])
    for task in config["tasks"]:
        special.update(task["inputs"] + task["outputs"])
        if not task["closed"]:
            special.update(task["temporary"])
    if any(inside(Path(p), bundle) or inside(bundle, Path(p)) for p in special):
        return True
    if any(inside(Path(ref["target"]), bundle) and not inside(Path(ref["source"]), bundle)
           for ref in report.get("static_refs", [])):
        return True
    for entry in report["files"]:
        if not inside(Path(entry["path"]), bundle):
            continue
        for reference in entry.get("refs", []):
            source, separator, line = reference.rpartition(":")
            origin = Path(source if separator and line.isdigit() else reference)
            if not inside(origin, bundle):
                return True
    return False


def inventory(config, state, incremental=False, full=False, quick=False):
    deep = full or (config["deep"] and not quick)
    protected = set(config["keep"])
    kiro_roots = (kiro_cli.custom_protected_roots(Path(config["_local_home"]))
                  if config.get("_local_home") else [])
    protected.update(kiro_roots)
    for task in config["tasks"]:
        protected.update(task["inputs"] + task["outputs"])
        if not task["closed"]:
            protected.update(task["temporary"])
    exclusions = config["exclude"] + [str(state)]
    exclusions.extend(str(Path(r) / name) for r in config["roots"]
                      for name in (".Trash", f".lumen-vault-{os.getuid()}"))
    manual = active_roots(config)
    manual_paths = set(map(Path, manual))
    desired_models = [(Path(item["path"]), item["tool"]) for item in config.get("model_roots", [])
                      if _under(Path(item["path"]), manual_paths)]
    locations, detected, installed, discovery_issues, suggestions = [], {}, None, set(), set()
    extensions = []
    cache_locations = []
    if config.get("local_enabled") and config.get("_local_home"):
        blocked = [Path(p) for p in exclusions + config.get("local_exclude", [])]
        locations, detected, installed, discovery_issues, suggestions, extensions = local.plan(
            Path(config["_local_home"]), config["_include_system"], blocked, quick=not deep,
            metadata_cache=config.setdefault("agent_metadata", {}) if incremental else None,
            authorized=tuple(map(Path, manual)),
            adapter_cache=config.setdefault("agent_discovery", {}) if incremental else None)
        locations += app_cleanup.extensions(Path(config["_local_home"]), installed,
                                            config.get("app_analysis", ()), set(blocked))
        exclusions += config.get("local_exclude", [])
    if config.get("_local_home"):
        cache_locations = developer_caches.locations(
            config["_local_home"], exclusions, authorized=manual, env=os.environ, scoped_only=installed is None)
        if installed is not None and cache_locations:
            automatic_locations = {row["path"]: row for row in locations}
            for row in cache_locations:
                automatic_locations[row["path"]] = {**automatic_locations.get(row["path"], {}), **row}
            locations = list(automatic_locations.values())
    projects = {p: list(a) for p, a in config["projects"].items()}
    for path, agents in detected.items():
        projects[str(path)] = sorted(set(projects.get(str(path), [])) | agents)
    automatic = [row["path"] for row in locations]
    model_scopes = {row["path"] for row in locations if row.get("model_store")} | {
        str(path) for path, _ in desired_models}
    exclusions += [str(Path(r) / name) for r in automatic
                   for name in (".Trash", f".lumen-vault-{os.getuid()}")]
    report = scan(manual + automatic, deep=deep, projects=projects,
                  keep=sorted(protected | model_scopes), exclude=exclusions,
                  hash_cache=config.setdefault("hash_cache", {}) if incremental else None, installed=installed,
                  agent_stores={Path(row["path"]): row["agent_store"] for row in locations if row.get("agent_store")},
                  metadata_only_roots=kiro_roots + [path for row in cache_locations if row["cache_layout"] != "xcode"
                                                    for path in (row["path"], *row["aliases"])],
                  metadata_only_file_ids={tuple(row["identity"]) for row in cache_locations
                                          if not row["directory"]},
                  browser_cache_home=Path(config["_local_home"]) if config.get("_local_home") else None,
                  trae_cli_home=trae_cli.custom_home(Path(config["_local_home"])) if config.get("_local_home") else None)
    report["issues"].extend(sorted(discovery_issues))
    report["local_locations"] = locations
    if installed is not None:
        app_cleanup.classify(report, Path(config["_local_home"]))
    chromium_cache.classify(report, config.get("app_analysis", ()) if installed is not None else ())
    report["developer_caches"] = developer_caches.classify(
        report, config["_local_home"], discovered=cache_locations) if cache_locations else []
    report["suggested_projects"] = sorted(set(report["suggested_projects"]) | suggestions)
    for lost in sorted(set(config["roots"])-set(active_roots(config))):
        report["issues"].append(lost + " · 授权目录离线或身份变化，请重新选择")
    log_owners = {r["app_path"] for r in report["files"] if r["decision"] == "safe"
                  and r.get("rule_id") == "vscode.1.95.3.main-log.v1"}
    for app in report["apps"]:
        can_manage = any(parent in manual_paths for parent in Path(app["path"]).parents)
        if (app["bundle_id"] in macmanage.SUPPORTED_BUNDLES and (can_manage or app["path"] in log_owners)
                and not app_protected(config, app, report)):
            try:
                proof = macmanage.app_snapshot(app["path"], fixture_roots=[t.parent for t in fixture_trash(config)])
                app["verified_install"] = True
                if can_manage:
                    app["uninstall_snapshot"] = proof
            except (OSError, ValueError) as error:
                app["uninstall_reason"] = str(error)
    home = Path(config["_local_home"]) if config.get("_local_home") else None
    observations = None
    if installed is not None:
        observations = macmanage.observe_installations(report["apps"], home, config["_include_system"],
                                                       set(map(Path, exclusions)), config.get("app_installations", {}))
        config["app_installations"] = observations
    remnants = {item["path"]: item for item in macmanage.residuals(
        state, manual, report, fixture_roots=[t.parent for t in fixture_trash(config)],
        operation_roots=operation_roots(config, report), observations=observations, home=home
    )}
    verified_apps = {app["path"] for app in report["apps"] if app.get("verified_install")}
    task_paths = {}
    for task in config["tasks"]:
        for field in ("inputs", "outputs", "temporary"):
            for target in task[field]:
                task_paths.setdefault(target, []).append(task)
    lab_roots = [t.parent for t in fixture_trash(config)]
    protected_paths = set(map(Path, protected))
    review_roots = set(map(Path, manual))
    if installed is not None:
        review_roots.update(auto_review_roots(Path(config["_local_home"])))
        review_roots.update(Path(row["path"]) for row in locations if row.get("app_cleanup"))
    for row in report["files"]:
        related = task_paths.get(row["path"], ())
        if related:
            row["projects"] = sorted(set(row["projects"]).union(t["root"] for t in related))
            row["agents"] = sorted(set(row["agents"]).union(t["agent"] for t in related))
            row["task_ids"] = sorted(t["id"] for t in related)
        if (row["decision"] == "safe" and row.get("rule_id") == "vscode.1.95.3.main-log.v1"
                and row["app_path"] not in verified_apps):
            row.update(decision="review", reason="当前安装的版本和发行方未通过完整校验")
        if (row["decision"] == "safe" and row.get("rule_id") == "fixture.rotated-log.v1"
                and not any(inside(Path(row["path"]), lab) for lab in lab_roots)):
            row.update(decision="review", reason="演练规则仅在本应用生成的样本目录内生效")
        remnant = remnants.get(row["path"])
        if remnant and not row["projects"] and row["decision"] in ("safe", "review"):
            proof = {k: remnant[k] for k in ("bundle_id", "app_path", "app_version", "origin", "category")}
            if "installer_version" in remnant:
                proof["installer_version"] = remnant["installer_version"]
            row.update(decision="review", residual=True, residual_proof=proof, reason=remnant["reason"])
        path = Path(row["path"])
        if _under(path, protected_paths):
            row.update(decision="keep", reason="用户标记保留或任务正在引用")
        if (installed is not None and row["decision"] == "review" and not _under(path, review_roots)
                and not (row.get("cleanup_kind") or row.get("developer_cache_review"))):
            row.update(decision="keep", reason="自动发现的位置仅盘点，可在扫描范围添加后审阅")
    report["model_inventory"] = {"models": [], "issues": [], "physical_bytes": 0, "unique_bytes": 0, "shared_bytes": 0}
    model_kinds = ("model", "symlink")
    if model_scopes or any(
            row["kind"] in model_kinds and (row["kind"] == "model" or Path(row["path"]).suffix.lower() in model_inventory.MODELS)
            or row["path"].endswith(("extra_model_paths.yaml", "extra_models_config.yaml", "/folder_paths.py"))
            or ("/models/" in row["path"] and "/comfyui/" in row["path"].casefold())
            for row in report["files"]):
        report["model_inventory"] = model_inventory.summarize(
            report, config.get("_local_home") or state, os.environ, model_roots=desired_models)
        model_paths = {p for model in report["model_inventory"]["models"] for p in model["files"]}
        for item in report["files"]:
            if item["path"] in model_paths:
                item.update(decision="keep", reason="模型文件、共享权重或模型依赖需要保留")
    report["residuals"] = [remnants[row["path"]] for row in report["files"]
                           if row.get("residual") and row["decision"] == "review"]
    local.summarize(report)
    if installed is not None:
        try:
            report["disk_usage"] = disk_usage.overview(report, Path(config["_local_home"]), config["_include_system"])
        except OSError:
            pass
    report["agent_inventory"] = local.agent_inventory(report, extensions)
    return report


def auto_review_roots(home):
    return [home / p for p in ("Downloads", "Library/Caches", "Library/Logs", "Library/Developer/Xcode/DerivedData")]


def operation_roots(config, report):
    roots = active_roots(config)
    if not config.get("local_enabled") or not config.get("_local_home"):
        return roots
    home = Path(config["_local_home"])
    supported = auto_review_roots(home) + [home / "Library/Application Support/Code"]
    supported += [Path(row["path"]) for row in report.get("local_locations", [])
                  if row.get("app_cleanup") or row.get("cache_review_root")]
    indexed = {row["path"]: row["identity"] for row in report.get("local_locations", [])}
    return roots + [str(root) for root in supported if str(root) in indexed and
                    indexed[str(root)] == root_identity(root) and
                    not any(inside(root, Path(p)) for p in config.get("local_exclude", []))]


def refresh(config, state, quick=False):
    report = inventory(config, state, incremental=True, quick=quick)
    totals = growth.totals(report["files"])
    usage = totals["projects"]
    report["usage_growth"] = growth.record(config, report, totals, quick=quick)
    baseline = config.get("usage", {})
    report["growth"] = {p: value - baseline[p] for p, value in usage.items() if p in baseline}
    report["scan_id"] = uuid.uuid4().hex
    report["alerts"] = [p for p, v in usage.items() if config["budget"] and v > config["budget"]
                        and time.time() >= config.get("snooze_until", 0)]
    config.update(usage=usage, report=report)
    return report


def perform(config, state, request, temporary_task=None, planned_paths=(), *, closeout_id=None, require_all=False):
    requested = paths(request.get("paths", []))
    action = request.get("action")
    if not requested or action not in ("quarantine", "clean", "trash"):
        raise ValueError("请选择文件和有效操作")
    preview = {r["path"]: r for r in config["report"].get("files", [])}
    fresh = inventory(config, state, full=True)
    current = {r["path"]: r for r in fresh["files"]}
    selected, skipped = [], []
    chosen = set(requested).union(planned_paths)
    manual = list(map(Path, active_roots(config)))
    manual_or_review = manual + (auto_review_roots(Path(config["_local_home"])) if config.get("_local_home") else [])
    previous_roots = set(operation_roots(config, config["report"]))
    roots = [root for root in operation_roots(config, fresh) if root in previous_roots]
    scoped_roots = tuple(map(Path, roots))
    idle_apps = {}
    for path in requested:
        old, row = preview.get(path), current.get(path)
        fields = ("dev", "ino", "size", "mtime_ns", "ctime_ns", "decision", "rule_id", "cleanup_kind", "app_path",
                  "developer_cache_review", "residual_proof")
        if not old or not row or any(old.get(f) != row.get(f) for f in fields):
            skipped.append({"path": path, "status": "skipped", "reason": "预演已过期，请重新扫描"})
            continue
        if (action != "clean" and not any(inside(Path(path), root) for root in manual_or_review)
                and not (row.get("cleanup_kind") or row.get("developer_cache_review"))):
            skipped.append({"path": path, "status": "skipped", "reason": "此位置仅支持低影响清理"})
            continue
        if row.get("cleanup_kind") == "compiled_code" and action != "quarantine":
            skipped.append({"path": path, "status": "skipped", "reason": "生成代码缓存仅支持可恢复隔离"})
            continue
        if row.get("residual") and action != "quarantine":
            skipped.append({"path": path, "status": "skipped", "reason": "应用残留仅支持可恢复隔离"})
            continue
        if require_all and not mcp_candidate(row, scoped_roots, state):
            skipped.append({"path": path, "status": "skipped", "reason": "草案的引用或保留状态发生变化"})
            continue
        if temporary_task and not eligible_temporary(config, temporary_task, row):
            skipped.append({"path": path, "status":"skipped", "reason":"任务登记身份或保护状态已改变"})
            continue
        if row.get("cleanup_kind") and row["decision"] == "review":
            identifier = row["bundle_id"]
            expected = row['app_path'] if row['cleanup_kind'] == 'compiled_code' else None
            identity = identifier, expected
            if identity not in idle_apps:
                idle_apps[identity] = app_cleanup.available(identifier, expected)
            if not idle_apps[identity]:
                skipped.append({"path": path, "status": "skipped", "reason": "请先退出应用，既白需要确认它已停止运行"})
                continue
        group = row.get("duplicate_group")
        copies = fresh.get("duplicates", {}).get(group, []) if group else []
        if copies and all(p in chosen for p in copies):
            skipped.append({"path": path, "status": "skipped", "reason": "重复组必须保留至少一份"})
            continue
        selected.append(row)
    if require_all and skipped:
        return {"action": action, "items": skipped + [
            {"path": row["path"], "status": "skipped", "reason": "草案已变化，整批等待重新审批"}
            for row in selected]}
    if selected and action == "trash":
        result = actions.execute(state, roots, selected, action,
                                 trash_override=lambda p: trash_destination(config, p))
    else:
        result = actions.execute(state, roots, selected, action, closeout_id=closeout_id) if selected else {"items": []}
    result.setdefault("items", []).extend(skipped)
    return result


def eligible_temporary(config, task, row):
    proof = task.get("temporary_snapshots", {}).get(row["path"])
    return bool(proof and Path(task["root"]) in Path(row["path"]).parents
                and proof["grant"] in active_roots(config)
                and proof["grant_id"] == config["root_ids"].get(proof["grant"])
                and proof["project_id"] == root_identity(task["root"])
                and proof["identity"] == [row.get(k) for k in SNAPSHOT_FIELDS]
                and row["decision"] in ("review", "safe") and row["nlink"] == 1
                and row["kind"] not in ("model", "symlink") and not row.get("refs")
                and not row.get("shared_owners") and not set(row.get("projects", [])).difference([task["root"]]))


def finish_task(config, state, task, previous_temporaries=()):
    enabled = config.get("automatic_rules", [])
    task["finish_batch_ids"] = []
    task["finish_skips"] = []
    task["closeout_id"] = uuid.uuid4().hex
    if task["id"].startswith("claude-session:"):
        seen = config.setdefault("finished_session_ids", [])
        if task["id"] not in seen:
            seen.append(task["id"])
    if not enabled:
        return []
    # Persist the closed state before the first move. Replayed hooks cannot start
    # another batch after a process interruption. The action journal covers moves.
    save_config(state, config)
    report = inventory(config, state, full=True)
    config["report"] = report
    declared = {Path(p) for t in config["tasks"] for p in t["temporary"]}
    declared.update(Path(p) for p in previous_temporaries)
    disposable = [p for p in integrations.automatic_paths(report, enabled)
                  if inside(Path(p), Path(task["root"])) and not any(inside(Path(p), d) for d in declared)]
    temporary, skips = [], []
    if integrations.TASK_TEMPORARY in enabled:
        current = {row["path"]: row for row in report["files"]}
        for path in task["temporary"]:
            row = current.get(path)
            if path not in task.get("temporary_snapshots", {}):
                reason = "登记时缺少文件身份快照或原授权已撤回"
            elif not row:
                reason = "文件已缺失、排除或所属卷不在线"
            elif row["decision"] not in ("review", "safe"):
                reason = row["reason"]
            elif not eligible_temporary(config, task, row):
                reason = "文件身份、归属或引用与登记条件不符"
            else:
                temporary.append(path)
                continue
            skips.append({"path":path, "status":"skipped", "reason":reason})
    # Both rules must jointly leave a copy even when they create different batches.
    planned = set(disposable + temporary)
    blocked = {p for group in report["duplicates"].values() if set(group) <= planned for p in group}
    results = []
    for action, chosen in (("quarantine", temporary), ("clean", disposable)):
        paths_to_run = [p for p in chosen if p not in blocked]
        skipped = [{"path":p, "status":"skipped", "reason":"重复组必须保留至少一份"} for p in chosen if p in blocked]
        if action == "quarantine":
            skipped.extend(skips)
        if not paths_to_run and not skipped:
            continue
        locations = {Path(p).parent for p in paths_to_run}
        before = volume_free(locations)
        result = {"action":action, "items":[]}
        if paths_to_run:
            result = perform(config, state, {"paths":paths_to_run, "action":action},
                             temporary_task=task if action == "quarantine" else None, planned_paths=planned,
                             closeout_id=task["closeout_id"])
        after = volume_free(locations)
        result.setdefault("action", action)
        result["items"].extend(skipped)
        measure_batch(config, result, before, after)
        results.append(result)
    task["finish_skips"] = [dict(item, action=result["action"]) for result in results
                            for item in result["items"] if item["status"] == "skipped" and "identity" not in item]
    return results


def fixture_trash(config):
    found = []
    for name, identity in config.get("labs", {}).items():
        root = Path(name)
        try:
            info = root.lstat()
        except FileNotFoundError:
            continue
        if (not root.is_symlink() and [info.st_dev, info.st_ino] == identity
                and any(inside(root, Path(r)) for r in active_roots(config))):
            found.append(root / ".Trash")
    return found


def trash_destination(config, path):
    for name in config.get("labs", {}):
        if inside(Path(path), Path(name)):
            expected = Path(name) / ".Trash"
            if expected not in fixture_trash(config):
                raise ValueError("演练根目录身份已改变")
            return expected
    return actions._trash_directory(Path(path))


def trash_roots(config):
    labs = fixture_trash(config)
    explicit = [Path(r) for r in active_roots(config) if Path(r).name == ".Trash"
                or Path(r).parent.name == ".Trashes"]
    return list(dict.fromkeys(explicit + labs)), labs


def volume_free(roots):
    free = {}
    for path in roots:
        try:
            dev = os.stat(path).st_dev
            stat = os.statvfs(path)
            free[dev] = stat.f_bavail * stat.f_frsize
        except OSError:
            continue
    return free


def measure_batch(config, result, before, after):
    processed = [i for i in result["items"] if i["status"] in
                 ("cleaned", "quarantined", "trashed", "restored", "purged")]
    samples = [dict(device=device, free_before=before[device], free_after=after[device],
                    delta=after[device] - before[device])
               for device in sorted(before.keys() & after.keys())] if processed else []
    delta = sum(item["delta"] for item in samples) if samples and before.keys() == after.keys() else None
    metrics = {"logical_processed_bytes":sum(i.get("size", 0) for i in processed),
               "measured_free_delta":delta, "measured_volumes":samples}
    result.update(metrics)
    if result.get("batch_id"):
        config.setdefault("measurements", {})[result["batch_id"]] = metrics


def followup(module, command, state, config, request):
    roots = active_roots(config) if module is macmanage else operation_roots(config, config["report"])
    if command == "restore" and request.get("beside") is True:
        return module.restore(state, roots, request["batch_id"], beside=True)
    return getattr(module, command)(state, roots, request["batch_id"])


def require_preview(config, request):
    expected = config["report"].get("scan_id")
    if not expected or request.get("scan_id") != expected:
        raise ValueError("当前清单已改变，请重新扫描并确认")


def observe_agent(config, state, request):
    event = agent_events.parse(request.get("agent"), request.get("event"), active_roots(config))
    if _under(Path(event["root"]), set(map(Path, config["exclude"] + config.get("local_exclude", [])))):
        raise ValueError("事件工作目录已排除")
    observations = config.setdefault("agent_observations", [])
    duplicate = any(item["event_id"] == event["event_id"] for item in observations)
    if not duplicate:
        event["received_at_ns"] = time.time_ns()
        observations.insert(0, event)
        del observations[100:]
        save_config(state, config)
    return {"event": event, "duplicate": duplicate}


def mcp_candidate(row, roots, state):
    if (row["decision"] not in ("safe", "review") or row["kind"] in ("symlink", "model") or row["nlink"] != 1
            or row.get("refs") or row.get("shared_container") or row.get("shared_owners")
            or len(row.get("projects", [])) > 1):
        return False
    try:
        actions._eligible(Path(row["path"]), roots, state)
    except ValueError:
        return False
    return True


def mcp_candidates(config, state):
    if config.get("mcp_enabled") is not True:
        return []
    report = config["report"]
    roots = tuple(map(Path, operation_roots(config, report)))
    if not roots:
        return []
    return [row for row in report.get("files", []) if mcp_candidate(row, roots, state)]


def recover_mcp_result(config, state, draft_id):
    draft = config.get("mcp_drafts", {}).get(draft_id) if isinstance(draft_id, str) else None
    if not draft or draft["status"] not in ("processing", "interrupted"):
        return
    batch = next((item for item in actions.history(state) if item.get("closeout_id") == f"mcp:{draft_id}"), None)
    if batch:
        mcp_review.finish(config, draft_id, batch)
        save_config(state, config)


def model_recovery_options(config, request):
    require_preview(config, request)
    report = config["report"]
    model = next((item for item in report.get("model_inventory", {}).get("models", [])
                  if item["id"] == request.get("model_id")), None)
    if model is None:
        raise ValueError("当前扫描没有这项模型，请重新盘点")
    return model_recovery.describe(model, report)


def selected_recovery_proof(config, request):
    options = model_recovery_options(config, request)
    proof = next((item for item in options if item.filename == request.get("filename")), None)
    if proof is None or any(key in request and request[key] != proof.details()[key]
                            for key in ("digest", "revision", "bytes")):
        raise ValueError("当前清单缺少与所选版本一致的模型恢复来源")
    return proof


def pin_recovery_recipe(config, state, request):
    proof = selected_recovery_proof(config, request)
    recipe = model_recovery.save_recipe(proof)
    identity = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()
    recipes = config.setdefault("model_recovery_recipes", {})
    if identity not in recipes and len(recipes) >= 100:
        raise ValueError("已保存 100 条恢复凭据，请先移除不需要的记录")
    recipes[identity] = recipe
    save_config(state, config)
    return {"recipe": dict(proof.details(), id=identity)}


def model_destination(config, state, local_home, raw):
    path = integrations.recorded_path(raw)
    grants = set(map(Path, active_roots(config)))
    if local_home is not None and not config.get("labs"):
        grants.add(Path(local_home) / "Downloads")
    excluded = {state, *SYSTEM_ROOTS, Path("/Library"), Path("/Applications")}
    excluded.update(map(Path, config["exclude"] + config.get("local_exclude", [])))
    excluded.update(Path(row["path"]) for row in config["report"].get("local_locations", [])
                    if row.get("model_store") or row.get("agent_store") or row.get("developer_cache"))
    excluded.update(Path(row["path"]) for row in config.get("model_roots", []))
    if local_home is not None:
        excluded.add(Path(local_home) / ".cache/huggingface")
        excluded.update(root for root, _ in model_inventory.locations(local_home, os.environ))
    def folded(value):
        return Path(unicodedata.normalize("NFC", str(value)).casefold())

    if (path is None or not _under(path, grants) or _under(folded(path), {folded(root) for root in excluded})
            or {part.casefold() for part in local.HIDDEN_SCOPE_NAMES}.intersection(part.casefold() for part in path.parts)):
        raise ValueError("请选择下载目录或已授权的普通文件夹")
    identity = root_identity(path)
    if not identity:
        raise ValueError("无法核对目标目录，请重新选取")
    return path, identity, excluded


def recover_model(config, state, lock, local_home, request, cancel):
    recipe_id = request.get("recipe_id")
    pinned = None
    if isinstance(recipe_id, str):
        pinned = config.get("model_recovery_recipes", {}).get(recipe_id)
        proof = model_recovery.read_recipe(pinned)
    else:
        proof = selected_recovery_proof(config, request)
    destination, identity, excluded = model_destination(config, state, local_home, request.get("destination"))

    @contextmanager
    def precommit():
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = load_config(state)
            if pinned is not None:
                if current.get("model_recovery_recipes", {}).get(recipe_id) != pinned:
                    raise ValueError("恢复凭据已移除，请重新选取")
            else:
                require_preview(current, request)
            fresh, current_identity, _ = model_destination(current, state, local_home, str(destination))
            if fresh != destination or current_identity != identity:
                raise ValueError("目标目录已变化，请重新选取")
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    fcntl.flock(lock, fcntl.LOCK_UN)
    try:
        return model_recovery.recover(proof, destination, cancel=cancel, excluded_roots=excluded,
                                      precommit=precommit)
    except (OSError, ValueError):
        if cancel is not None and cancel():
            return {"status": "cancelled"}
        raise


def project_archive_scope(config, state, project, destination, include_system):
    source = actions._path(project)
    target = actions._path(destination)
    excluded = {state, *map(Path, config['exclude'] + config.get('local_exclude', []))}
    protected = {Path('/Library'), Path('/Applications'), *SYSTEM_ROOTS, *excluded}
    if (source == Path('/') or _under(source, protected) or source.name in local.HIDDEN_SCOPE_NAMES
            or inside(source, target) or inside(target, source) or _under(target, protected)):
        raise ValueError('请选择已识别的工程和独立磁盘目录')
    if include_system and Path('/Volumes') not in target.parents:
        raise ValueError('请选择挂载在「卷」下的外置磁盘目录')
    report = config['report']
    manual = set(map(Path, active_roots(config)))
    indexed = next((row['identity'] for row in report.get('local_locations', [])
                    if row.get('path') == str(source) and row.get('group') == 'Agent 工程'), None)
    if str(source) not in report.get('projects', {}) or not (
            _under(source, manual) or indexed and indexed == root_identity(source)):
        raise ValueError('工程的盘点身份或授权已变化，请重新扫描')
    return source, target, excluded


def archive_project(config, state, lock, request, include_system, cancel):
    require_preview(config, request)
    if request['cmd'] == 'project_archive_preview':
        source, destination, excluded = project_archive_scope(
            config, state, request['project'], request['destination'], include_system
        )
        plan = project_archive.preview(source, destination, excluded, cancel)
        config['project_archive_preview'] = plan
        save_config(state, config)
        return {key: value for key, value in plan.items() if key not in ('manifest', 'source_id', 'destination_id')}

    plan = config.get('project_archive_preview')
    if not plan or request.get('preview_id') != plan['preview_id']:
        raise ValueError('请先预览工程归档')
    _, _, excluded = project_archive_scope(config, state, plan['source'], plan['destination'], include_system)

    @contextmanager
    def precommit():
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = load_config(state)
            require_preview(current, request)
            if current.get('project_archive_preview') != plan:
                raise ValueError('归档预览已改变，请重新确认')
            _, _, active_exclusions = project_archive_scope(current, state, plan['source'], plan['destination'], include_system)
            if active_exclusions != excluded:
                raise ValueError('归档授权或排除范围已变化')
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    fcntl.flock(lock, fcntl.LOCK_UN)
    return project_archive.archive(plan, excluded, cancel=cancel, precommit=precommit)


def dispatch(state, request, local_home=None, include_system=False, *, cancel=None):
    state = Path(state).expanduser().absolute()
    if not isinstance(request, dict):
        raise ValueError("需要 JSON 对象")
    cmd = request.get("cmd")
    if cmd == "startup_disk_layout":
        return apfs_layout.startup_layout(include_system)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError("状态目录必须为当前用户所有，仅本人可读写")
    with (state / ".service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if cmd == "space_file_ranking":
            return space_tree.read_file_ranking(state, request)
        if cmd == "size_tree" and request.get("refresh") is not True:
            cached = space_tree.read_level(state, request.get("path") or local_home or Path.home(),
                                           scope=request.get("scope"))
            if cached is not None:
                return cached
        config = load_config(state)
        if local_home is not None:
            config.update(_local_home=str(local_home), _include_system=include_system)
        if cmd in ('project_archive_preview', 'project_archive'):
            try:
                return archive_project(config, state, lock, request, include_system, cancel)
            except project_archive.Cancelled:
                return {'status': 'cancelled'}
            except OSError as error:
                if error.errno in (errno.ENOENT, errno.ENODEV, errno.EIO, errno.ESTALE):
                    raise ValueError('工程或目标磁盘暂时无法读取，原工程仍在原位置') from error
                if error.errno == errno.ENOSPC:
                    raise ValueError('目标磁盘剩余空间不足，原工程仍在原位置') from error
                raise
        if cmd == "disk_category_details":
            home = Path(local_home) if local_home is not None else Path.home()
            fcntl.flock(lock, fcntl.LOCK_UN)
            return {"category_details": disk_usage.indexed_details(config["report"], home, include_system)}
        if cmd == "scan_disk_usage":
            if local_home is None or config.get("labs"):
                raise ValueError("当前工作区不支持启动盘分类盘点")
            fcntl.flock(lock, fcntl.LOCK_UN)
            return disk_usage.scan_disk(Path(local_home), include_system, config["report"],
                                        [state, *config["exclude"], *config.get("local_exclude", [])])
        if cmd == "agent_event":
            return observe_agent(config, state, request)
        if cmd == "session_cleanup_draft":
            require_preview(config, request)
            event = next((item for item in config.get("agent_observations", ())
                          if item["event_id"] == request.get("event_id")), None)
            if not event or not _under(Path(event["root"]), set(map(Path, active_roots(config)))):
                raise ValueError("会话观察已移除或工程未授权")
            return task_closeout.observation_draft(event, config["report"])
        if cmd == "model_runtime":
            models = config["report"].get("model_inventory", {}).get("models", [])
            return model_runtime.check(models, request.get("tool"))
        if cmd == "docker_cache_usage":
            require_preview(config, request)
            selected = request.get("group_id")
            groups = config["report"].get("developer_caches", ())
            if (local_home is None or config.get("labs") or
                    not any(row['id'] == selected and row.get('sizing') == 'vm_image' for row in groups)):
                raise ValueError("请先盘点 Docker Desktop 的虚拟磁盘")
            socket_path = Path(local_home) / docker_cache.SOCKET_PATH
            excluded = config['exclude'] + config.get('local_exclude', [])
            if any(inside(Path(str(socket_path).casefold()), Path(path.casefold())) for path in excluded):
                return {'status': 'unavailable'}
            fcntl.flock(lock, fcntl.LOCK_UN)
            return docker_cache.check(Path(local_home))
        if cmd == "model_recovery_options":
            return {"options": [item.details() for item in model_recovery_options(config, request)]}
        if cmd == "model_pin":
            return pin_recovery_recipe(config, state, request)
        if cmd == "model_forget":
            recipe_id = request.get("recipe_id")
            if isinstance(recipe_id, str):
                config.get("model_recovery_recipes", {}).pop(recipe_id, None)
                save_config(state, config)
            return {"status": "removed"}
        if cmd == "model_recover":
            return recover_model(config, state, lock, local_home, request, cancel)
        if cmd == "mcp_summary":
            return mcp_review.summary(config, mcp_candidates(config, state))
        if cmd == "mcp_draft":
            draft = mcp_review.create_draft(config, mcp_candidates(config, state),
                                            request.get("snapshot"), request.get("aliases"))
            save_config(state, config)
            return draft
        if cmd == "mcp_status":
            draft_id, token = request.get("draft_id"), request.get("status_token")
            status = mcp_review.status(config, draft_id, token)
            if status["status"] == "interrupted":
                recover_mcp_result(config, state, draft_id)
                status = mcp_review.status(config, draft_id, token)
            if status["status"] == "pending" and not any(
                    item["draft_id"] == draft_id for item in mcp_review.pending(config, mcp_candidates(config, state))):
                draft = config["mcp_drafts"][draft_id]
                draft["status"] = "stale"
                draft.pop("items", None)
                save_config(state, config)
                status = mcp_review.status(config, draft_id, token)
            return status
        if cmd == "mcp_pending":
            drafts = mcp_review.pending(config, mcp_candidates(config, state)) if config.get("mcp_drafts") else []
            return {"drafts": drafts}
        if cmd == "mcp_decline":
            mcp_review.discard(config, request.get("draft_id"))
            save_config(state, config)
            return {"status": "rejected"}
        last = None
        completed_batches = []
        duplicate = False
        startup = cmd == "scan_local" and request.get("startup") is True
        pending_on_launch = startup and config.get("mcp_enabled") is True and config.get("mcp_drafts") and bool(
            mcp_review.pending(config, mcp_candidates(config, state)))
        if pending_on_launch:
            cmd = "status"
        if cmd == "size_tree":
            labs = list(map(Path, config.get("labs", {})))
            target = Path(request.get("path") or (labs[0] if labs else config.get("_local_home") or Path.home()))
            scope = Path(request.get("scope") or target)
            if not inside(target, scope):
                raise ValueError("所选目录不在当前盘点范围内")
            if labs and not any(inside(scope, root) for root in labs):
                raise ValueError("演练只读取样本目录")
            space_tree.build_index(state, scope, [state, *config["exclude"], *config.get("local_exclude", [])])
            level = space_tree.read_level(state, target, scope=scope, validate=False)
            if level is None:
                raise ValueError("目录在盘点时发生变化，请重新盘点")
            return level
        if cmd == "fixture":
            space_tree.invalidate(state)
            root = Path(create_fixture())
            (root / ".Trash").mkdir(mode=0o700)
            (root / ".Trash" / "old-fixture.txt").write_text("synthetic trash")
            st = root.stat()
            config.setdefault("labs", {})[str(root)] = [st.st_dev, st.st_ino]
            save_config(state, config)
            return {"root": str(root)}
        measures_space = cmd in ("run","purge","restore","empty_trash","uninstall","mcp_approve")
        if (measures_space or cmd in ("task", "session_end") or
                any(key in request for key in ("exclude", "local_exclude", "roots"))):
            space_tree.invalidate(state)
        before_space = volume_free(operation_roots(config, config["report"])) if measures_space else {}
        if cmd in ("run", "uninstall", "empty_trash"):
            require_preview(config, request)
        if cmd == "scan_local":
            if not config.get("_local_home") or config.get("labs"):
                raise ValueError("当前工作区不支持本机盘点")
            config["local_enabled"] = True
            if not startup:
                config["deep"] = bool(request.get("deep", False))
        elif cmd == "scan_app":
            if not config.get("local_enabled"):
                raise ValueError("请先完成本机盘点")
            app = request["path"]
            if not any(item["path"] == app for item in config["report"].get("apps", [])):
                raise ValueError("当前应用清单已变化，请重新扫描")
            config["app_analysis"] = sorted(set(config.get("app_analysis", ())) | {app})
        elif cmd == "scan":
            if "roots" in request and (request["roots"] != config["roots"] or request.get("renew_roots")):
                assign_roots(config, request["roots"], state, request.get("renew_roots", ()))
            config["deep"] = bool(request.get("deep", config["deep"]))
        elif cmd == "settings":
            apply_settings(config, request, state)
        elif cmd == "task":
            identifier = request.get("id") or request["root"] + "|" + request["agent"]
            prior = next((t for t in config["tasks"] if t["id"] == identifier), None)
            if prior and request.get("closed") is True:
                if (request["root"], request["agent"]) != (prior["root"], prior["agent"]):
                    raise ValueError("任务标识对应其他工程或 Agent")
                if prior["closed"]:
                    duplicate = True
                else:
                    # A close-only request keeps all registered protections.
                    closing = {**prior, **request}
                    for key in ("inputs", "outputs"):
                        closing[key] = list(dict.fromkeys(prior[key] + request.get(key, [])))
                    task = remember_task(config, closing)
                    completed_batches = finish_task(config, state, task, previous_temporaries=prior["temporary"])
            else:
                remember_task(config, request)
        elif cmd == "run":
            last = perform(config, state, request)
        elif cmd == "mcp_approve":
            draft_id = request.get("draft_id")
            approved = mcp_review.take(config, mcp_candidates(config, state), draft_id, request.get("paths"))
            save_config(state, config)
            try:
                last = perform(config, state, {"paths": approved, "action": "quarantine"},
                               closeout_id=f"mcp:{draft_id}", require_all=True)
            except (OSError, ValueError, RuntimeError):
                mcp_review.finish(config, draft_id, None)
                save_config(state, config)
                raise
            mcp_review.finish(config, draft_id, last)
            save_config(state, config)
        elif cmd == "session_end":
            task = integrations.claude_session_end(request["event"], active_roots(config))
            prior = next((t for t in config["tasks"] if t["id"] == task["id"]), None)
            if prior and (prior["root"], prior["agent"]) != (task["root"], task["agent"]):
                raise ValueError("会话标识对应其他工程")
            if (prior and prior["closed"]) or task["id"] in config.get("finished_session_ids", []):
                return {"duplicate": True, "task_id": task["id"]}
            if prior:
                prior["closed"] = True
                task = prior
            else:
                task = remember_task(config, task)
            completed_batches = finish_task(config, state, task)
        elif cmd in ("trash_list", "empty_trash", "uninstall"):
            if cmd == "uninstall":
                target = request["path"]
                old = next((a.get("uninstall_snapshot") for a in config["report"]["apps"] if a["path"] == target), None)
                if not old:
                    raise ValueError("该应用缺少可验证的卸载规则")
                current = inventory(config, state, full=True)
                verified = next((app for app in current["apps"] if app["path"] == target), None)
                if not verified or verified.get("uninstall_snapshot") != old:
                    raise ValueError("应用有保留项、引用或快照变化，请重新扫描")
                last = macmanage.uninstall(state, active_roots(config), old, fixture_roots=[t.parent for t in fixture_trash(config)])
            else:
                allowed, labs = trash_roots(config)
                if cmd == "empty_trash":
                    selected = set(paths(request.get("paths", [])))
                    previous = [r for vol in config.get("trash_preview", []) for r in vol["items"] if r["path"] in selected]
                    if not selected or selected != {r["path"] for r in previous}:
                        raise ValueError("请先查看废纸篓并选择已预览的条目")
                    current = inventory(config, state, full=True)
                    ready = [r for r in previous if not app_protected(config, r, current)]
                    last = macmanage.empty_trash(allowed, ready, fixture_trash=labs)
                    last["items"].extend({"path":r["path"],"status":"skipped","reason":"用户保留、排除或工程引用"}
                                         for r in previous if r not in ready)
                config["trash_preview"] = macmanage.trash_inventory(allowed, fixture_trash=labs)
        elif cmd in ("restore", "purge") and str(request["batch_id"]).startswith("app-"):
            last = followup(macmanage, cmd, state, config, request)
        elif cmd in ("restore", "purge"):
            last = followup(actions, cmd, state, config, request)
        elif cmd != "status":
            raise ValueError("未知操作")
        if completed_batches:
            last = completed_batches[-1]
        if last is not None:
            if not completed_batches:
                measure_batch(config, last, before_space, volume_free(operation_roots(config, config["report"])))
            if cmd == "empty_trash":
                import datetime
                last.update(id="trash-" + uuid.uuid4().hex, action="empty_trash",
                            created_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
                config.setdefault("trash_history", []).insert(0, last)
        if cmd != "status":
            refresh(config, state, quick=startup or cmd == "scan_app")
            save_config(state, config)
        dashboard = dict(config.get("report", {}))
        for key, default in (("files", []), ("issues", []), ("projects", {}), ("apps", []), ("duplicates", {})):
            dashboard.setdefault(key, default)
        dashboard.update({k: config[k] for k in ("keep", "exclude", "roots", "tasks", "budget", "deep", "usage")})
        dashboard["configured_projects"] = config["projects"]
        dashboard["local_exclude"] = config.get("local_exclude", [])
        dashboard["model_roots"] = config.get("model_roots", [])
        dashboard["model_recovery_recipes"] = [
            dict(model_recovery.read_recipe(value).details(), id=key)
            for key, value in config.get("model_recovery_recipes", {}).items()
        ]
        dashboard["mcp_enabled"] = config.get("mcp_enabled", False)
        dashboard["mcp_startup_deferred"] = bool(pending_on_launch)
        dashboard["automatic_rules"] = config.get("automatic_rules", [])
        dashboard["trash_volumes"] = config.get("trash_preview", [])
        dashboard["history"] = actions.history(state)
        dashboard["history"].extend(macmanage.history(state))
        dashboard["history"].extend(config.get("trash_history", []))
        dashboard["history"].sort(key=lambda b:b.get("created_at",""), reverse=True)
        for batch in dashboard["history"]:
            batch.update(config.get("measurements", {}).get(batch["id"], {}))
        dashboard["task_closeouts"] = task_closeout.summarize(
            config["tasks"], dashboard, dashboard["history"])
        observations = config.get("agent_observations", [])
        granted = set(map(Path, active_roots(config))) if observations else set()
        dashboard["agent_observations"] = [item for item in observations
                                           if _under(Path(item["root"]), granted)]
        if completed_batches:
            dashboard["last_actions"] = completed_batches
        if duplicate:
            dashboard["duplicate"] = True
        if last is not None:
            dashboard["last_action"] = last
        return dashboard
