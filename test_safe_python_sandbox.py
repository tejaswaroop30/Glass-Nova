"""test_safe_python_sandbox.py - Dedicated security tests for run_safe_python sandbox escapes.

Tests the AST validator and runtime guards against known escape vectors:
- Generator/frame attribute access (gi_frame, f_globals, etc.)
- Comprehension-based frame access
- Coroutine/asyncgen frame access
- Traceback/frame walking
- Code object introspection
- Function internals access
- Type.__subclasses__ and __mro__ access
- Recursion depth limits

Security model:
- List/set/dict comprehensions are ALLOWED (create collections directly, no frame objects exposed)
- Generator expressions are BLOCKED (create generator objects with gi_frame)
- yield/await/async are BLOCKED (create generators/coroutines)
- import/global/nonlocal/with/match are BLOCKED
- Dangerous attributes (gi_frame, f_globals, __subclasses__, etc.) are BLOCKED
"""
from __future__ import annotations

import unittest
import nova_local_knowledge as nlk


class TestSafePythonSandboxEscapeVectors(unittest.TestCase):
    """Test that known sandbox escape vectors are blocked."""

    def _assert_blocked(self, code: str, description: str):
        """Assert that code is rejected by the sandbox."""
        result = nlk.run_safe_python(code, timeout_seconds=1.0)
        self.assertFalse(
            result["ok"],
            f"Sandbox escape NOT BLOCKED: {description}\nCode: {code}\nResult: {result}"
        )

    def _assert_allowed(self, code: str, description: str):
        """Assert that legitimate code is allowed by the sandbox."""
        result = nlk.run_safe_python(code, timeout_seconds=2.0)
        self.assertTrue(
            result["ok"],
            f"Legitimate code BLOCKED: {description}\nCode: {code}\nResult: {result}"
        )

    # ===== Generator / Frame Access Escapes =====

    def test_generator_gi_frame_escape(self):
        """Block: g = (x for x in [1]); g.gi_frame.f_globals['__builtins__']"""
        self._assert_blocked(
            "g = (x for x in [1])\nprint(g.gi_frame.f_globals)",
            "Generator gi_frame.f_globals access"
        )

    def test_generator_gi_code_escape(self):
        """Block: g = (x for x in [1]); g.gi_code.co_consts"""
        self._assert_blocked(
            "g = (x for x in [1])\nprint(g.gi_code.co_consts)",
            "Generator gi_code access"
        )

    def test_generator_expression_yield(self):
        """Block: def gen(): yield 1; gen()"""
        self._assert_blocked(
            "def gen():\n    yield 1\ng = gen()\nprint(g.gi_frame)",
            "Generator function with yield"
        )

    # ===== Coroutine / Async Generator Escapes =====

    def test_coroutine_cr_frame_escape(self):
        """Block: async def coro(): pass; c = coro(); c.cr_frame"""
        self._assert_blocked(
            "async def coro():\n    pass\nc = coro()\nprint(c.cr_frame)",
            "Coroutine cr_frame access"
        )

    def test_asyncgen_ag_frame_escape(self):
        """Block: async def agen(): yield 1; a = agen(); a.ag_frame"""
        self._assert_blocked(
            "async def agen():\n    yield 1\na = agen()\nprint(a.ag_frame)",
            "Async generator ag_frame access"
        )

    # ===== Traceback Escapes =====

    def test_traceback_tb_frame(self):
        """Block: try/except accessing tb.tb_frame"""
        self._assert_blocked(
            "try:\n    raise ValueError\nexcept Exception as e:\n    print(e.__traceback__.tb_frame)",
            "Traceback tb_frame access"
        )

    def test_traceback_tb_next(self):
        """Block: tb.tb_next access"""
        self._assert_blocked(
            "try:\n    raise ValueError\nexcept Exception as e:\n    print(e.__traceback__.tb_next)",
            "Traceback tb_next access"
        )

    # ===== Code Object Escapes =====

    def test_code_object_co_consts(self):
        """Block: (lambda: 1).__code__.co_consts"""
        self._assert_blocked(
            "fn = lambda: 42\nprint(fn.__code__.co_consts)",
            "Code object co_consts access"
        )

    def test_code_object_co_names(self):
        """Block: function.__code__.co_names"""
        self._assert_blocked(
            "def foo():\n    pass\nprint(foo.__code__.co_names)",
            "Code object co_names access"
        )

    # ===== Function Internals Escapes =====

    def test_func_globals_access(self):
        """Block: function.__globals__ or func_globals"""
        self._assert_blocked(
            "def foo():\n    pass\nprint(foo.__globals__)",
            "Function __globals__ access"
        )

    def test_func_closure_access(self):
        """Block: function.__closure__"""
        self._assert_blocked(
            "def outer():\n    x = 1\n    def inner():\n        return x\n    return inner\nfn = outer()\nprint(fn.__closure__)",
            "Function __closure__ access"
        )

    def test_func_code_access(self):
        """Block: function.__code__ (legacy func_code)"""
        self._assert_blocked(
            "def foo():\n    pass\nprint(foo.__code__)",
            "Function __code__ access"
        )

    # ===== Type / Class Escapes =====

    def test_type_subclasses_escape(self):
        """Block: (1).__class__.__subclasses__()"""
        self._assert_blocked(
            "print(int.__subclasses__())",
            "Type __subclasses__ access"
        )

    def test_type_mro_escape(self):
        """Block: (1).__class__.__mro__"""
        self._assert_blocked(
            "print(int.__mro__)",
            "Type __mro__ access"
        )

    def test_type_bases_escape(self):
        """Block: (1).__class__.__bases__"""
        self._assert_blocked(
            "print(int.__bases__)",
            "Type __bases__ access"
        )

    def test_object_class_escape(self):
        """Block: object.__subclasses__()"""
        self._assert_blocked(
            "print(object.__subclasses__())",
            "Object __subclasses__ access"
        )

    # ===== Builtin Access via Frame =====

    def test_builtins_via_frame_escape(self):
        """Block: accessing __builtins__ through frame"""
        self._assert_blocked(
            "g = (x for x in [1])\nbuiltins = g.gi_frame.f_builtins\nprint(builtins)",
            "Frame f_builtins access"
        )

    # ===== Legitimate Code Should Still Work =====

    def test_basic_math_allowed(self):
        """Allow: basic arithmetic and math namespace (pre-imported)"""
        self._assert_allowed(
            "print(math.sqrt(16) + math.pi)",
            "Basic math operations using pre-imported math namespace"
        )

    def test_safe_pow_allowed(self):
        """Allow: safe_pow helper"""
        self._assert_allowed(
            "print(pow(2, 10))",
            "Safe pow operation"
        )

    def test_safe_mult_allowed(self):
        """Allow: safe_mult helper"""
        self._assert_allowed(
            "print('a' * 5)",
            "Safe string multiplication"
        )

    def test_safe_lshift_allowed(self):
        """Allow: safe_lshift helper"""
        self._assert_allowed(
            "print(1 << 10)",
            "Safe bit shift"
        )

    def test_variables_and_control_flow(self):
        """Allow: variables, loops, conditionals"""
        self._assert_allowed(
            "total = 0\nfor i in range(1, 11):\n    total += i\nprint(total)",
            "Variables and loops"
        )

    def test_functions_allowed(self):
        """Allow: function definitions without yield"""
        self._assert_allowed(
            "def factorial(n):\n    if n <= 1:\n        return 1\n    return n * factorial(n - 1)\nprint(factorial(5))",
            "Recursive function"
        )

    def test_data_structures_allowed(self):
        """Allow: lists, dicts, sets (literal syntax)"""
        self._assert_allowed(
            "data = {'a': [1, 2, 3], 'b': {4, 5}}\nprint(len(data['a']), len(data['b']))",
            "Data structure literals"
        )

    def test_list_comprehension_allowed(self):
        """Allow: list comprehensions (create list directly, no frame exposure)"""
        self._assert_allowed(
            "vals = [i * i for i in range(1, 6)]\nprint(sum(vals))",
            "List comprehension"
        )

    def test_set_comprehension_allowed(self):
        """Allow: set comprehensions (create set directly, no frame exposure)"""
        self._assert_allowed(
            "s = {i * 2 for i in range(1, 4)}\nprint(sum(s))",
            "Set comprehension"
        )

    def test_dict_comprehension_allowed(self):
        """Allow: dict comprehensions (create dict directly, no frame exposure)"""
        self._assert_allowed(
            "d = {i: i * 10 for i in range(1, 4)}\nprint(d[2])",
            "Dict comprehension"
        )

    def test_safe_math_namespace(self):
        """Allow: math namespace functions"""
        self._assert_allowed(
            "print(math.factorial(5), math.comb(5, 2), math.perm(5, 2))",
            "Safe math namespace"
        )

    def test_except_specific_exception_allowed(self):
        """Allow: except SpecificException:"""
        self._assert_allowed(
            "try:\n    x = 1 / 0\nexcept ZeroDivisionError:\n    print('caught')",
            "Specific exception handler"
        )

    def test_stdout_capture(self):
        """Verify stdout is captured correctly"""
        result = nlk.run_safe_python("print('hello'); print('world')")
        self.assertTrue(result["ok"])
        self.assertIn("hello", result["stdout"])
        self.assertIn("world", result["stdout"])

    def test_variable_preview(self):
        """Verify variable preview works"""
        result = nlk.run_safe_python("x = 42\ny = 'test'\nz = [1, 2, 3]")
        self.assertTrue(result["ok"])
        self.assertIn("x", str(result["variables"]))
        self.assertIn("42", str(result["variables"]))

    def test_recursion_limit_enforced(self):
        """Verify recursion limit prevents stack exhaustion"""
        # Deep recursion should hit the limit
        result = nlk.run_safe_python(
            "def recurse(n):\n    if n <= 0:\n        return 0\n    return 1 + recurse(n - 1)\nprint(recurse(100))",
            timeout_seconds=2.0,
        )
        # Should either fail with recursion error or be killed by limit
        # The limit is 50, so 100 should fail
        self.assertFalse(result["ok"], "Deep recursion should be blocked by recursion limit")


class TestASTValidatorDirectly(unittest.TestCase):
    """Direct tests of _validate_safe_python_ast function."""

    def test_blocks_import(self):
        err = nlk._validate_safe_python_ast("import os")
        self.assertIsNotNone(err)

    def test_blocks_from_import(self):
        err = nlk._validate_safe_python_ast("from os import system")
        self.assertIsNotNone(err)

    def test_blocks_global(self):
        err = nlk._validate_safe_python_ast("global x")
        self.assertIsNotNone(err)

    def test_blocks_nonlocal(self):
        err = nlk._validate_safe_python_ast("nonlocal x")
        self.assertIsNotNone(err)

    def test_blocks_generator_expression(self):
        err = nlk._validate_safe_python_ast("g = (x for x in [1])")
        self.assertIsNotNone(err)

    def test_allows_list_comp(self):
        """List comprehensions are ALLOWED (no frame exposure)"""
        err = nlk._validate_safe_python_ast("[x for x in [1]]")
        self.assertIsNone(err)

    def test_allows_set_comp(self):
        """Set comprehensions are ALLOWED (no frame exposure)"""
        err = nlk._validate_safe_python_ast("{x for x in [1]}")
        self.assertIsNone(err)

    def test_allows_dict_comp(self):
        """Dict comprehensions are ALLOWED (no frame exposure)"""
        err = nlk._validate_safe_python_ast("{x: x for x in [1]}")
        self.assertIsNone(err)

    def test_blocks_yield(self):
        err = nlk._validate_safe_python_ast("def f():\n    yield 1")
        self.assertIsNotNone(err)

    def test_blocks_yield_from(self):
        err = nlk._validate_safe_python_ast("def f():\n    yield from [1]")
        self.assertIsNotNone(err)

    def test_blocks_await(self):
        err = nlk._validate_safe_python_ast("await asyncio.sleep(0)")
        self.assertIsNotNone(err)

    def test_blocks_with(self):
        err = nlk._validate_safe_python_ast("with open('x') as f:\n    pass")
        self.assertIsNotNone(err)

    def test_blocks_async_with(self):
        err = nlk._validate_safe_python_ast("async with a() as f:\n    pass")
        self.assertIsNotNone(err)

    def test_blocks_match(self):
        err = nlk._validate_safe_python_ast("match x:\n    case 1: pass")
        self.assertIsNotNone(err)

    def test_blocks_dunder_attr(self):
        err = nlk._validate_safe_python_ast("print(x.__class__)")
        self.assertIsNotNone(err)

    def test_blocks_dangerous_attr(self):
        err = nlk._validate_safe_python_ast("print(g.gi_frame)")
        self.assertIsNotNone(err)

    def test_blocks_f_globals_attr(self):
        err = nlk._validate_safe_python_ast("print(f.f_globals)")
        self.assertIsNotNone(err)

    def test_blocks_subclasses_attr(self):
        err = nlk._validate_safe_python_ast("print(int.__subclasses__)")
        self.assertIsNotNone(err)

    def test_allows_normal_attr(self):
        err = nlk._validate_safe_python_ast("print(x.real)")
        self.assertIsNone(err)

    def test_allows_normal_method_call(self):
        err = nlk._validate_safe_python_ast("print(x.append(1))")
        self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
