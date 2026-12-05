import subprocess
import tempfile
import unittest
from pathlib import Path

import kotlin_ast_lint


SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<checkstyle version="4.3">
  <file name="{file_path}">
    <error line="12" column="5" severity="warning" message="Empty catch block." source="detekt.EmptyCatchBlock" />
    <error line="30" column="1" severity="warning" message="Method too complex (19/16)." source="detekt.CyclomaticComplexMethod" />
  </file>
</checkstyle>
"""


class KotlinAstLintTest(unittest.TestCase):
    def test_parse_checkstyle_xml_maps_blockers_and_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            kt = repo / "app" / "src" / "main" / "java" / "Foo.kt"
            kt.parent.mkdir(parents=True)
            kt.write_text("fun a() {}\n", encoding="utf-8")

            findings = kotlin_ast_lint.parse_checkstyle_xml(
                SAMPLE_XML.format(file_path=str(kt)), repo,
            )
            self.assertEqual(len(findings), 2)
            self.assertEqual(findings[0].rule_id, "detekt:EmptyCatchBlock")
            self.assertEqual(findings[0].severity, "blocker")
            self.assertEqual(findings[0].file, "app/src/main/java/Foo.kt")
            self.assertEqual(findings[0].line, 12)
            self.assertEqual(findings[1].rule_id, "detekt:CyclomaticComplexMethod")
            self.assertEqual(findings[1].severity, "warning")

    def test_check_files_gracefully_skips_when_detekt_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            kt = repo / "app" / "src" / "main" / "java" / "Foo.kt"
            kt.parent.mkdir(parents=True)
            kt.write_text("fun a() {}\n", encoding="utf-8")
            rep = kotlin_ast_lint.check_files(
                repo, ["app/src/main/java/Foo.kt"], cmd=[],
            )
            self.assertFalse(rep.available)
            self.assertTrue(rep.passed)

    def test_check_files_runs_injected_detekt_and_fails_on_blocker(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            kt = repo / "app" / "src" / "main" / "java" / "Foo.kt"
            kt.parent.mkdir(parents=True)
            kt.write_text("fun a() {}\n", encoding="utf-8")

            def _fake_run(argv, **kwargs):
                for idx, arg in enumerate(argv):
                    if arg == "--report" and idx + 1 < len(argv):
                        xml_out = Path(argv[idx + 1].split(":", 1)[1])
                        xml_out.write_text(SAMPLE_XML.format(file_path=str(kt)), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 2, stdout="", stderr="")

            rep = kotlin_ast_lint.check_files(
                repo,
                ["app/src/main/java/Foo.kt", "app/src/test/java/FooTest.kt"],
                cmd=["detekt"],
                run_fn=_fake_run,
            )
            self.assertTrue(rep.available)
            self.assertFalse(rep.passed)
            self.assertEqual(len(rep.blockers), 1)
            self.assertEqual(len(rep.warnings), 1)
            self.assertIn("detekt:EmptyCatchBlock", rep.summary)

    def test_discover_detekt_cmd_prefers_env_jar_then_vendor_then_path(self):
        with tempfile.TemporaryDirectory() as td:
            jar = Path(td) / "detekt.jar"
            jar.write_bytes(b"jar")
            cmd = kotlin_ast_lint.discover_detekt_cmd(
                env_jar=str(jar),
                which_fn=lambda x: "/usr/bin/java" if x == "java" else None,
            )
            self.assertEqual(cmd, ["/usr/bin/java", "-jar", str(jar)])

            cmd_path = kotlin_ast_lint.discover_detekt_cmd(
                env_jar="",
                vendor_jar=Path(td) / "missing.jar",
                which_fn=lambda x: "/usr/local/bin/detekt" if x == "detekt" else None,
            )
            self.assertEqual(cmd_path, ["/usr/local/bin/detekt"])


if __name__ == "__main__":
    unittest.main()
