"""Structure checks for the caster/ split."""
import ast
import glob
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_no_local_variable_shadows_the_state_module():
    """A local named `state` hides caster.state, and `state.current_session_id` then fails at run time only."""
    bad = []
    for path in glob.glob(os.path.join(ROOT, "caster", "*.py")):
        for f in ast.walk(ast.parse(open(path).read())):
            if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nodes = list(ast.walk(f))
            assigns = any(isinstance(n, ast.Name) and n.id == "state" and isinstance(n.ctx, ast.Store) for n in nodes)
            reads_module = any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "state" for n in nodes)
            if assigns and reads_module:
                bad.append(f"{os.path.basename(path)}:{f.lineno} {f.name}")
    assert not bad, bad
