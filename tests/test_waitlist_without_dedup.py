import ast
from pathlib import Path
from unittest.mock import Mock
import pytest

SOURCE = Path(__file__).resolve().parents[1] / "lambdas/milestone6/milestone6_lambda.py"

class ApiError(Exception):
    pass

def load(name, **ns):
    tree = ast.parse(SOURCE.read_text())
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name], type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns[name]

def test_duplicate_guard_reads_revision_before_entries():
    table = Mock()
    table.get_item.return_value = {"Item": {"joinRevision": 1}}
    def entries(slot):
        table.get_item.assert_called_once_with(Key={"PK":"SLOT#A","SK":"META"}, ConsistentRead=True)
        return [{"patientId":"15","status":"WAITING"}]
    guard = load("slot_waitlist_guard", waitlist=table, active_slot_entries=entries, ApiError=ApiError, MAX_SLOT_WAITLIST=5)
    with pytest.raises(ApiError, match="already joined"):
        guard("A","15")

def test_competing_joins_share_revision_condition():
    table = Mock()
    table.get_item.return_value = {"Item":{"joinRevision": 3}}
    guard = load("slot_waitlist_guard", waitlist=table, active_slot_entries=lambda slot: [], ApiError=ApiError, MAX_SLOT_WAITLIST=5, serialize=lambda v:v)
    first, second = guard("A","15"), guard("A","15")
    assert first == second
    update = first["Update"]
    assert update["ConditionExpression"] == "joinRevision = :old"
    assert update["ExpressionAttributeValues"] == {":old":{"N":"3"},":next":{"N":"4"}}
    # Simulate first transaction committing; second's old revision is stale.
    table.get_item.return_value = {"Item":{"joinRevision":4}}
    assert guard("A","16")["Update"]["ExpressionAttributeValues"][":old"] == {"N":"4"}

def test_no_patient_slot_mapping_in_lambda():
    assert "WAITLIST_DEDUP" not in SOURCE.read_text()
