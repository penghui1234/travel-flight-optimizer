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


def test_save_solve_status_closes_cost_optimization_string():
    """成功求解写回的 JSON 不得因 cost_optimization 缺引号而损坏。"""
    path = os.path.join(ROOT, "stepfunctions", "state-machine.json")
    with open(path, encoding="utf-8") as handle:
        states = json.load(handle)["States"]

    body = states["SaveSolveStatus"]["Arguments"]["Body"]
    assert '& $costOptimization & "' + chr(92) + '",' in body
    assert '& $costReason & ' + chr(34) + chr(92) + chr(34) + '}' + chr(34) in body
