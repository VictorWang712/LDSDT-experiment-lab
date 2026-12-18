"""期末命令的离线测试：check-req 的检查项，final → submit final 的一致性门槛（用假的运行代替 iCode）。"""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ldsdt_kit import config, final, runner

ROOT = Path(__file__).resolve().parents[1]
TIMESHEET = ROOT / "tasks" / "public" / "timesheet.md"


def _req(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "requirement.md"
    p.write_text(text, encoding="utf-8")
    return p


def test_check_req_accepts_renamed_public_requirement(tmp_path):
    text = TIMESHEET.read_text(encoding="utf-8").replace("id: timesheet", "id: worklog", 1)
    rc = final.check_requirement(_req(tmp_path, text), ROOT)
    assert rc.ok, rc.errors
    assert rc.counts == {"frs": 15, "rules": 11, "scenarios": 22}


def test_check_req_rejects_course_id_and_bad_scale(tmp_path):
    rc = final.check_requirement(TIMESHEET, ROOT)
    assert any("已有的需求" in e for e in rc.errors)

    text = TIMESHEET.read_text(encoding="utf-8").replace("id: timesheet", "id: worklog", 1)
    # 只留前 5 个场景：规模不足，且有 FR 没被覆盖
    head, _, rest = text.partition("# 验收场景")
    items = rest.split("\n- id: ")
    short = head + "# 验收场景" + "\n- id: ".join(items[:6]) + "\n```\n"
    rc = final.check_requirement(_req(tmp_path, short), ROOT)
    assert any("验收场景 5 个" in e for e in rc.errors), rc.errors
    assert any("没有被任何场景覆盖" in e for e in rc.errors)


def test_check_req_header_and_duplicates(tmp_path):
    text = TIMESHEET.read_text(encoding="utf-8").replace("id: timesheet", "id: Work_Log", 1)
    text = text.replace('allowed_dependencies: ["标准库"]', 'allowed_dependencies: ["requests"]')
    text = text.replace("- **FR-002**", "- **FR-001**", 1)
    text = text.replace("covers: [FR-001, FR-002, R-007]", "covers: [FR-001, FR-099]", 1)
    rc = final.check_requirement(_req(tmp_path, text), ROOT)
    joined = "\n".join(rc.errors)
    assert "只能由小写字母" in joined
    assert "只用标准库" in joined
    assert "重复定义：FR-001" in joined
    assert "FR-099" in joined


# ------------------------------------------------------------------ final → submit final

def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "G98-icode"
    root.mkdir()
    shutil.copytree(ROOT / "ldsdt_kit", root / "ldsdt_kit", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "tasks", root / "tasks")
    shutil.copy(ROOT / "pyproject.toml", root / "pyproject.toml")
    shutil.copy(ROOT / ".gitignore", root / ".gitignore")
    wf = root / ".chrys" / "workflows" / "ldsdt" / "ldsdt.py"
    wf.parent.mkdir(parents=True)
    wf.write_text("workflow = None\n", encoding="utf-8")
    (root / "final").mkdir()
    text = TIMESHEET.read_text(encoding="utf-8").replace("id: timesheet", "id: worklog", 1)
    (root / "final" / "requirement.md").write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
    monkeypatch.chdir(root)

    solution = ROOT.parent / "reference" / "solutions" / "timesheet"
    calls = []

    def fake_run_task(root_, lab, req, timeout, run_dir=None):
        calls.append((lab, timeout))
        if run_dir.exists():
            shutil.rmtree(run_dir)
        run_dir.mkdir(parents=True)
        shutil.copyfile(req.path, run_dir / "input.md")
        if solution.is_dir():
            shutil.copytree(solution, run_dir / "repo", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        else:  # 只有模版仓库时：生成一个装不上的仓库，照样走完流程
            (run_dir / "repo").mkdir()
            (run_dir / "repo" / "README.md").write_text("x", encoding="utf-8")
        (run_dir / "repo" / "build").mkdir(exist_ok=True)
        (run_dir / "repo" / "build" / "keep.txt").write_text("被 .gitignore 的 build/ 规则忽略", encoding="utf-8")
        record = {"lab": lab, "task_id": req.id, "outcome": "completed", "elapsed_seconds": 1.0,
                  "timeout_seconds": timeout, "session_id": "s", "run_id": "r", "usage": {}}
        (run_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
        return record

    monkeypatch.setattr(runner, "run_task", fake_run_task)
    monkeypatch.setattr(final.sync, "sync_agents", lambda verbose=False: True)
    monkeypatch.setattr(final.doctor, "ensure_pull_merges", lambda root: None)
    monkeypatch.setattr(final.doctor, "checks", lambda root, offline=False: [
        {"name": "工作流 ldsdt", "ok": True}, {"name": "系统不调用评测工具", "ok": True}])
    return SimpleNamespace(root=root, calls=calls)


def test_final_run_and_submit_gate(repo):
    root = repo.root
    assert final.final_cmd(SimpleNamespace(no_run=False, verbose=False)) == 0
    assert repo.calls == [(4, config.FINAL_TIMEOUT)]
    result = json.loads((root / "final" / "result.json").read_text(encoding="utf-8"))
    assert result["requirement_id"] == "worklog" and result["check_req"]["ok"]
    assert final.submit_gate(root) == []
    paths = final.submit_paths(root)
    assert "final/run/repo/build/keep.txt" in paths and "final/result.json" in paths

    # 写技术报告、改 design-choices 不影响提交
    (root / "final" / "report.md").write_text("报告", encoding="utf-8")
    (root / "design-choices.yaml").write_text("lab1: {}\n", encoding="utf-8")
    assert final.submit_gate(root) == []

    # 改系统 → 不能提交
    wf = root / ".chrys" / "workflows" / "ldsdt" / "ldsdt.py"
    wf.write_text("workflow = 1\n", encoding="utf-8")
    assert any("系统文件" in p for p in final.submit_gate(root))
    wf.write_text("workflow = None\n", encoding="utf-8")
    assert final.submit_gate(root) == []

    # 手改运行产物 → 不能提交；--no-run 不会把手改后的产物「洗白」
    readme = root / "final" / "run" / "repo" / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\n手改\n", encoding="utf-8")
    assert any("运行产物" in p for p in final.submit_gate(root))
    final.final_cmd(SimpleNamespace(no_run=True, verbose=False))
    assert any("运行产物" in p for p in final.submit_gate(root))

    # 改需求 → 不能提交；重新运行后恢复
    req = root / "final" / "requirement.md"
    req.write_text(req.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert any("requirement.md" in p for p in final.submit_gate(root))
    assert final.final_cmd(SimpleNamespace(no_run=False, verbose=False)) == 0
    assert final.submit_gate(root) == []


def test_submit_final_commits_and_tags(repo, monkeypatch):
    from ldsdt_kit import submit
    root = repo.root
    final.final_cmd(SimpleNamespace(no_run=False, verbose=False))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    assert submit.run(SimpleNamespace(lab="final", no_push=True)) == 0
    files = _git(root, "ls-tree", "-r", "--name-only", "final-submit").stdout.split()
    assert "final/run/repo/build/keep.txt" in files
    assert "final/result.json" in files and "final/run/run.json" in files
    assert _git(root, "log", "-1", "--format=%s", "final-submit").stdout.strip() == "ldsdt submit final"
