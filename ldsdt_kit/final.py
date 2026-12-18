"""期末项目：ldsdt check-req（检查自拟需求）、ldsdt final（在自拟需求上运行系统并自查）、submit final 的提交门槛。

- 需求放在 final/requirement.md，A、B 两个仓库中的这份文件必须相同。
- 运行目录是 final/run/（每次运行前清空）：生成的仓库在 final/run/repo/，运行记录在 final/run/run.json。
- final/result.json 记下运行时需求、系统文件与运行产物的哈希。提交时三者必须与运行时一致：
  运行后改了系统要重新运行；运行产物不得手工修改。
- 自查只运行本组需求中的验收场景，不是期末成绩：期末交付由助教在干净环境中复评（另有补充场景、双平台安装）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import config, doctor, sync
from .acceptance import evaluate
from .checks import _scenario_error
from .common import (
    append_jsonl, bad, die, git, git_state, info, kit_hash, ldsdt_dir, now_iso, ok, platform_label, read_json,
    repo_root, warn, write_json,
)
from .reqdoc import _section, _split_front_matter, parse, parse_scenario_items

FINAL_DIR = "final"
REQUIREMENT = "requirement.md"
RUN_DIR = "run"
RESULT = "result.json"

# 不计入「系统版本」的路径：运行产物、期末目录、本地记录、C 的记录、课程提供的文件。
_SYSTEM_SKIP_DIRS = {"runs", FINAL_DIR, ".ldsdt", "research", "ldsdt_kit", "tasks", "docs", ".git", ".sandbox-tmp"}
_SYSTEM_SKIP_FILES = {"README.md", "LICENSE", "design-choices.yaml"}
# 运行产物中不计入哈希、也不提交的文件（缓存、虚拟环境、安装产生的文件）
_ARTIFACT_SKIP_PARTS = {"__pycache__", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_ARTIFACT_SKIP_SUFFIXES = (".pyc", ".pyo", ".pyd")

ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
DEF_RE = {"FR": re.compile(r"^\s*[-*]\s*\*\*(FR-\d{3})\*\*", re.M), "R": re.compile(r"^\s*[-*]\s*\*\*(R-\d{3})\*\*", re.M)}
NONDETERMINISM = re.compile(r"当前(日期|时间|时刻)|今天|系统时间|随机|\brandom\b", re.I)
NFR_RE = re.compile(r"^\s*[-*]\s*\*\*(NFR-\d{3})\*\*", re.M)


# ------------------------------------------------------------------ check-req

@dataclass
class ReqCheck:
    path: Path
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    req_id: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {"path": self.path.as_posix(), "ok": self.ok, "id": self.req_id, "counts": self.counts,
                "errors": self.errors, "warnings": self.warnings}


def course_requirement_ids(root: Path) -> set[str]:
    """课程中已有的需求 id：公开需求、练习需求，以及原期末需求 gradebook。"""
    ids = {"library", "timesheet", "gradebook"}
    for p in [*(root / "tasks" / "public").glob("*.md"), *(root / "tasks" / "practice").glob("*.md")]:
        try:
            ids.add(str(_split_front_matter(p.read_text(encoding="utf-8"))[0]["id"]))
        except (OSError, ValueError, KeyError, yaml.YAMLError):
            ids.add(p.stem)
    return ids


def check_requirement(path: Path, root: Path) -> ReqCheck:
    """期末需求的自动检查：格式、环境声明与规模（《期末项目》页面中的前三条约束）。原创性另由助教判断。"""
    rc = ReqCheck(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        rc.errors.append(f"无法读取 {path}：{e}")
        return rc
    try:
        meta, body = _split_front_matter(text)
    except (ValueError, yaml.YAMLError) as e:
        rc.errors.append(f"YAML 头：{e}")
        return rc
    E, W = rc.errors.append, rc.warnings.append

    # ---- YAML 头
    rid = str(meta.get("id"))
    rc.req_id = rid
    if not ID_RE.match(rid):
        E(f"id {rid!r} 只能由小写字母、数字和连字符组成，以字母开头，2–40 个字符")
    if rid in course_requirement_ids(root):
        E(f"id {rid!r} 与课程中已有的需求相同；期末需求不得与公开或练习需求雷同")
    if not str(meta.get("title") or "").strip():
        E("YAML 头缺少 title")
    env = meta.get("environment") if isinstance(meta.get("environment"), dict) else {}
    if str(env.get("python", "")) != "3.12":
        E('YAML 头的 environment.python 必须是 "3.12"')
    deps = env.get("allowed_dependencies")
    if deps != ["标准库"]:
        E('YAML 头的 environment.allowed_dependencies 必须是 ["标准库"]（只用标准库）')
    iface = meta.get("interface") if isinstance(meta.get("interface"), dict) else {}
    if iface.get("type") != "cli":
        E("YAML 头的 interface.type 必须是 cli")
    command = str(iface.get("command_name") or "").strip()
    if not command:
        E("YAML 头缺少 interface.command_name（命令名）")
    if not str(iface.get("data_dir") or "").strip():
        W("YAML 头没有 interface.data_dir：建议写明数据存放在当前目录下的哪个目录")

    # ---- 章节
    sections = {t: _section(body, t) for t in ("背景", "规则", "功能需求", "验收场景")}
    for t, s in sections.items():
        if not s.strip():
            E(f"缺少一级标题「# {t}」或其下没有内容")
    if not _section(body, "非功能需求").strip():
        W("没有「# 非功能需求」一节（公开需求中有，建议保留）")

    # ---- FR 与规则：编号格式、重复
    defined: dict[str, list[str]] = {}
    for kind, sec in (("FR", "功能需求"), ("R", "规则")):
        ids = DEF_RE[kind].findall(sections[sec])
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            E(f"{sec}中的编号重复定义：{', '.join(dup)}")
        defined[kind] = list(dict.fromkeys(ids))
    frs, rules = defined["FR"], defined["R"]
    rc.counts.update(frs=len(frs), rules=len(rules))
    if not config.FINAL_FR_RANGE[0] <= len(frs) <= config.FINAL_FR_RANGE[1]:
        E(f"功能需求 {len(frs)} 条，要求 {config.FINAL_FR_RANGE[0]}–{config.FINAL_FR_RANGE[1]} 条"
          "（每条写成「- **FR-001** ……」）")
    if len(rules) < config.FINAL_MIN_RULES:
        E(f"规则 {len(rules)} 条，要求至少 {config.FINAL_MIN_RULES} 条（每条写成「- **R-001** ……」）")

    # ---- 验收场景
    blocks = re.findall(r"```ya?ml\s*\n(.*?)```", sections["验收场景"], re.S)
    if sections["验收场景"].strip() and not blocks:
        E("「验收场景」一节中没有 ```yaml 代码块")
    items: list = []
    for n, block in enumerate(blocks, 1):
        try:
            data = yaml.safe_load(block)
        except yaml.YAMLError as e:
            E(f"验收场景第 {n} 个 YAML 代码块无法解析：{e}")
            continue
        if not isinstance(data, list):
            E(f"验收场景第 {n} 个 YAML 代码块必须是列表")
            continue
        items += data
    seen: set[str] = set()
    good = []
    covered: set[str] = set()
    known = set(frs) | set(rules) | set(NFR_RE.findall(_section(body, "非功能需求")))
    for n, item in enumerate(items, 1):
        label = str(item["id"]) if isinstance(item, dict) and item.get("id") is not None else f"第 {n} 个场景"
        err = _scenario_error(item)
        if err:
            E(f"{label}：{err}")
            continue
        if label in seen:
            E(f"{label}：场景编号重复")
            continue
        seen.add(label)
        covers = [str(c) for c in item.get("covers") or []]
        if not covers:
            E(f"{label}：covers 为空，要写明它覆盖哪些 FR 或规则")
        unknown = [c for c in covers if c not in known]
        if unknown:
            E(f"{label}：covers 中的 {', '.join(unknown)} 在功能需求、规则和非功能需求中都没有定义")
        covered |= set(covers)
        good.append(item)
        if command and any(s["run"] and str(s["run"][0]) == command for s in item["steps"]):
            W(f"{label}：run 不应包含命令名 {command}（评测时会自动加上 ldsdt-run.json 中的启动命令）")
    rc.counts["scenarios"] = len(items)
    lo, hi = config.FINAL_SCENARIO_RANGE
    if not lo <= len(items) <= hi:
        E(f"验收场景 {len(items)} 个，要求 {lo}–{hi} 个")
    uncovered = [f for f in frs if f not in covered]
    if uncovered:
        E(f"以下功能需求没有被任何场景覆盖：{', '.join(uncovered)}")
    try:
        parse_scenario_items(good)
    except ValueError as e:  # 理论上 _scenario_error 已拦下
        E(f"验收场景：{e}")

    # ---- 提示
    hits = sorted({m.group(0) for m in NONDETERMINISM.finditer(sections["功能需求"] + sections["规则"])})
    if hits:
        W(f"需求中出现「{'」「'.join(hits)}」：输出必须确定，日期、时间与随机数只能由命令参数传入")
    return rc


def print_check(rc: ReqCheck) -> None:
    c = rc.counts
    if c:
        info(f"  id {rc.req_id}：功能需求 {c.get('frs', '?')} 条，规则 {c.get('rules', '?')} 条，"
             f"验收场景 {c.get('scenarios', '?')} 个")
    for e in rc.errors:
        bad(e)
    for w in rc.warnings:
        warn(w)
    if rc.ok:
        ok("需求检查通过（格式、环境与规模）。是否与课程已有需求雷同、规则是否清楚，由助教评分时判断。")
    else:
        info(f"\n共 {len(rc.errors)} 处问题，修改后重新运行 `uv run ldsdt check-req`。")


def check_req_cmd(args) -> int:
    root = repo_root()
    path = Path(args.requirement) if args.requirement else root / FINAL_DIR / REQUIREMENT
    if not path.is_file():
        die(f"找不到需求文档：{path}（期末需求放在 {FINAL_DIR}/{REQUIREMENT}）")
    info(f"== 检查 {path}")
    rc = check_requirement(path, root)
    print_check(rc)
    if rc.ok and args.repo:
        repo = Path(args.repo)
        info(f"\n== 在 {repo} 上运行本需求的验收场景")
        acc = evaluate(repo, parse(path))
        print_acceptance(acc.to_dict(), verbose=True)
    return 0 if rc.ok else 1


# ------------------------------------------------------------------ 哈希

def _norm_bytes(p: Path) -> bytes:
    return p.read_bytes().replace(b"\r\n", b"\n")


def system_files(root: Path) -> list[str]:
    """组成「系统版本」的文件：仓库中除运行产物、期末目录、C 的记录与课程提供文件以外的全部文件。"""
    r = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    names = [n for n in r.stdout.split("\0") if n] if r.returncode == 0 else [
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    out = []
    for n in sorted(set(names)):
        parts = n.split("/")
        if parts[0] in _SYSTEM_SKIP_DIRS or n in _SYSTEM_SKIP_FILES or not (root / n).is_file():
            continue
        if any(x in _ARTIFACT_SKIP_PARTS for x in parts) or n.endswith(_ARTIFACT_SKIP_SUFFIXES):
            continue
        out.append(n)
    return out


def artifact_files(run_dir: Path) -> list[Path]:
    """运行产物（final/run/ 下）中要提交、要核对的文件。"""
    out = []
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(run_dir).parts
        if any(x in _ARTIFACT_SKIP_PARTS or x.endswith(".egg-info") for x in parts) or p.suffix in _ARTIFACT_SKIP_SUFFIXES:
            continue
        out.append(p)
    return out


def _hash_files(base: Path, rels: list[str]) -> str:
    h = hashlib.sha256()
    for rel in rels:
        h.update(rel.encode() + b"\0")
        h.update(hashlib.sha256(_norm_bytes(base / rel)).digest())
    return h.hexdigest()[:16]


def system_hash(root: Path) -> str:
    return _hash_files(root, system_files(root))


def artifact_hash(run_dir: Path) -> str:
    return _hash_files(run_dir, [p.relative_to(run_dir).as_posix() for p in artifact_files(run_dir)])


def file_hash(p: Path) -> str | None:
    return hashlib.sha256(_norm_bytes(p)).hexdigest()[:16] if p.is_file() else None


# ------------------------------------------------------------------ ldsdt final

def print_acceptance(acc: dict, verbose: bool) -> None:
    if not acc["install_ok"]:
        bad(f"生成的仓库未能安装：{acc['contract_detail'] or acc['install_detail']}")
        return
    passed = sum(s["passed"] for s in acc["scenarios"])
    (ok if passed == len(acc["scenarios"]) else warn)(
        f"本组验收场景 {passed}/{len(acc['scenarios'])} 通过；README {'有' if acc['readme_ok'] else '缺失'}，"
        f"--help {'正常' if acc['help_ok'] else '失败'}")
    if verbose:
        for s in acc["scenarios"]:
            if not s["passed"]:
                info(f"      {s['id']}：{'；'.join(s['failures'])}")


def final_cmd(args) -> int:
    root = repo_root()
    fdir = root / FINAL_DIR
    req_path = fdir / REQUIREMENT
    run_dir = fdir / RUN_DIR
    result_path = fdir / RESULT
    if not req_path.is_file():
        die(f"找不到 {FINAL_DIR}/{REQUIREMENT}。请先把本组的需求文档放在这里（A、B 两个仓库中必须相同）。")

    info("== 检查需求")
    rc = check_requirement(req_path, root)
    print_check(rc)
    if not rc.ok:
        return 1
    req = parse(req_path)

    old = read_json(result_path, {}) or {}
    if args.no_run:
        if not (run_dir / "run.json").is_file() or not old:
            die(f"没有已有的运行产物（{FINAL_DIR}/{RUN_DIR}/run.json 与 {FINAL_DIR}/{RESULT}），请先运行 `uv run ldsdt final`。")
        record = read_json(run_dir / "run.json", {}) or {}
    else:
        info("\n== 同步智能体")
        if not sync.sync_agents(verbose=False):
            return 1
        ok("已同步")
        info("\n== 环境检查")
        doctor.ensure_pull_merges(root)
        checks_ = doctor.checks(root)
        if not any(c["name"] == "工作流 ldsdt" and c["ok"] for c in checks_):
            die("工作流 ldsdt 无法加载，不能运行。")
        if not all(c["ok"] for c in checks_ if c["name"] == "系统不调用评测工具"):
            die("系统引用了评测工具 ldsdt_kit，不能运行。")
        if git_state(root)["dirty"]:
            warn("仓库中有未提交的改动。提交时系统文件必须与运行时完全一致，运行后请不要再改系统。")
        from .runner import run_task
        timeout = config.FINAL_TIMEOUT
        info(f"\n== 在 {req.id} 上运行完整系统")
        record = run_task(root, 4, req, timeout, run_dir)

    info("\n== 自查：在生成的仓库上运行本组验收场景（不是期末成绩）")
    acc = evaluate(run_dir / "repo", req).to_dict()
    print_acceptance(acc, args.verbose)

    if args.no_run:
        result = dict(old)
        if artifact_hash(run_dir) != old.get("artifact_hash"):
            warn(f"{FINAL_DIR}/{RUN_DIR}/ 中的运行产物与运行结束时不一致。运行产物不得手工修改，"
                 "这样的结果不能提交，请重新运行 `uv run ldsdt final`。")
    else:
        result = {
            "time": now_iso(), "kit_version": config.KIT_VERSION, "kit_hash": kit_hash(root),
            "platform": platform_label(), "git": git_state(root),
            "requirement_id": req.id, "requirement_hash": file_hash(req_path),
            "system_hash": system_hash(root), "system_files": len(system_files(root)),
            "artifact_hash": artifact_hash(run_dir),
            "run": {k: record.get(k) for k in ("outcome", "elapsed_seconds", "timeout_seconds", "failed_node",
                                                "session_id", "run_id")},
        }
    result["check_req"] = rc.to_dict() | {"path": f"{FINAL_DIR}/{REQUIREMENT}"}
    result["self_check"] = {"time": now_iso(), **acc}
    write_json(result_path, result)
    append_jsonl(ldsdt_dir(root) / "grade-history.jsonl",
                 {"lab": "final", "time": now_iso(), "no_run": args.no_run, "platform": platform_label(),
                  "kit_version": config.KIT_VERSION, "git": git_state(root), "outcome": record.get("outcome"),
                  "pass_rate": acc["pass_rate"]})

    info("")
    if record.get("outcome") != "completed":
        warn(f"本次运行没有正常结束（{record.get('outcome')}，节点 {record.get('failed_node') or '-'}）。"
             "已经生成的产物照常评分；截止前可以改进系统后重新运行，以最后一次提交为准。")
        err = str(record.get("error") or "").strip().splitlines()
        if err:
            info(f"      出错信息：{err[-1][:300]}")
    info(f"详细结果：{FINAL_DIR}/{RESULT}。确认后运行 `uv run ldsdt submit final` 提交（标签 final-submit）。")
    return 0


# ------------------------------------------------------------------ submit final 的门槛

def submit_gate(root: Path) -> list[str]:
    """返回不能提交的原因；空列表表示可以提交。"""
    fdir = root / FINAL_DIR
    run_dir = fdir / RUN_DIR
    result = read_json(fdir / RESULT, {}) or {}
    record = read_json(run_dir / "run.json", {}) or {}
    problems = []
    if not result or not record:
        return [f"还没有期末运行结果，请先运行 `uv run ldsdt final`。"]
    rc = check_requirement(fdir / REQUIREMENT, root)
    if not rc.ok:
        problems.append("需求检查未通过，运行 `uv run ldsdt check-req` 查看。")
    if file_hash(fdir / REQUIREMENT) != result.get("requirement_hash") or \
            file_hash(run_dir / "input.md") != result.get("requirement_hash"):
        problems.append(f"{FINAL_DIR}/{REQUIREMENT} 在运行后被修改过。改了需求要重新运行 `uv run ldsdt final`。")
    if system_hash(root) != result.get("system_hash"):
        problems.append("系统文件（工作流、智能体配置等）在运行后被修改过。提交的生成仓库必须由提交的系统版本生成："
                        "请撤销这些改动，或重新运行 `uv run ldsdt final`。")
    if artifact_hash(run_dir) != result.get("artifact_hash"):
        problems.append(f"{FINAL_DIR}/{RUN_DIR}/ 中的运行产物在运行后被修改过。运行产物不得手工修改，"
                        "请重新运行 `uv run ldsdt final`。")
    if int(record.get("timeout_seconds") or 0) > config.FINAL_TIMEOUT:
        problems.append(f"运行时长上限超过 {config.FINAL_TIMEOUT // 60} 分钟。")
    return problems


def submit_paths(root: Path) -> list[str]:
    """submit final 要强制加入的文件（绕过 Python 通用 .gitignore 规则，如生成仓库中的 lib/、build/）。"""
    fdir = root / FINAL_DIR
    paths = [fdir / REQUIREMENT, fdir / RESULT, *artifact_files(fdir / RUN_DIR)]
    return [p.relative_to(root).as_posix() for p in paths if p.is_file()]
