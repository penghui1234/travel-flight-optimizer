"""审核流程顺序回归测试：先资源确认，再规则审核。"""
import json
import os


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_state_machine_reviews_resources_before_constraints():
    path = os.path.join(ROOT, "stepfunctions", "state-machine.json")
    with open(path, encoding="utf-8") as handle:
        states = json.load(handle)["States"]

    completed = states["CheckConstraintValidation"]["Choices"][0]
    assert completed["Next"] == "WaitForResourceReview"
    assert states["WaitForResourceReview"]["Next"] == "WaitForConstraintReview"
    assert states["WaitForConstraintReview"]["Next"] == "SaveApprovedConstraints"
    assert states["SaveApprovedConstraints"]["Next"] == "Solve"


def test_session_steps_show_resources_before_constraints():
    path = os.path.join(ROOT, "web", "templates", "session.html")
    with open(path, encoding="utf-8") as handle:
        template = handle.read()

    assert template.index("2. 资源确认") < template.index("3. 规则审核")


def test_solve_result_written_by_lambda_not_state_machine():
    """solve_result.json 由 Solver Lambda 用 json.dumps 落盘(2026-12-30 审查应修-3)。

    状态机不再字符串拼接该文件(原因文本含引号/换行时旧拼接产出非法 JSON),
    SaveSolveStatus/SaveInfeasibleStatus 两个拼接态已删除,Solve 直接进决策等待。
    """
    path = os.path.join(ROOT, "stepfunctions", "state-machine.json")
    with open(path, encoding="utf-8") as handle:
        raw = handle.read()
        states = json.loads(raw)["States"]

    assert "SaveSolveStatus" not in states
    assert "SaveInfeasibleStatus" not in states
    assert states["Solve"]["Next"] == "WaitForReviewDecision"
    assert "solveStatus" not in raw
    assert "solveReasons" not in raw
