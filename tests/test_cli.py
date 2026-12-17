import errno
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.conftest import expected_sample_outline

from dxit.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "Sample.java"


def test_cli_outline(tmp_repo, capsysbinary):
    code = main(["outline", str(tmp_repo / "src" / "Sample.java")])
    out = capsysbinary.readouterr().out
    assert code == 0
    assert out.decode("utf-8") == expected_sample_outline("src/Sample.java")
    assert b"\r" not in out


def test_cli_path_forms(tmp_repo, capsys, monkeypatch):
    absolute = str(tmp_repo / "src" / "Sample.java")
    monkeypatch.chdir(tmp_repo)
    for arg in (absolute, "src/Sample.java"):
        assert main(["outline", arg]) == 0
        assert capsys.readouterr().out.splitlines()[0].startswith("# src/Sample.java  ")
    monkeypatch.chdir(tmp_repo / "src")
    assert main(["outline", "Sample.java"]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("# src/Sample.java  ")


@pytest.mark.skipif(sys.platform != "win32", reason="backslash is a path separator only on Windows")
def test_cli_backslash_path(tmp_repo, capsys, monkeypatch):
    monkeypatch.chdir(tmp_repo)
    assert main(["outline", "src\\Sample.java"]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("# src/Sample.java  ")


def test_cli_path_with_spaces(tmp_path, capsys):
    repo = tmp_path / "my repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src" / "Sample.java").write_bytes(FIXTURE.read_bytes())
    assert main(["outline", str(repo / "src" / "Sample.java")]) == 0
    assert capsys.readouterr().out.startswith("# src/Sample.java  59 lines")


def test_cli_slice_single(tmp_repo, capsys):
    assert main(["slice", str(tmp_repo / "src" / "Sample.java"), "greet:29"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# src/Sample.java  greet:29  L29-L31  syntax  ")
    assert "30\t        return name;\n" in out


def test_cli_slice_doc_flag(tmp_repo, capsys):
    assert main(["slice", str(tmp_repo / "src" / "Sample.java"), "greet:20", "--doc"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "19\t    /** Doc for greet. */"


def test_cli_slice_candidates_exit_zero(tmp_repo, capsys):
    assert main(["slice", str(tmp_repo / "src" / "Sample.java"), "greet"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("# src/Sample.java  greet  2 candidates  syntax  ")
    assert "greet:29  " in out


def test_cli_no_match(tmp_repo, capsys, monkeypatch):
    monkeypatch.chdir(tmp_repo)
    assert main(["slice", "src/Sample.java", "nope"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "dx: no member 'nope' in src/Sample.java (try: dx outline src/Sample.java)\n"
    )


def test_cli_malformed_selector(tmp_repo, capsys):
    assert main(["slice", str(tmp_repo / "src" / "Sample.java"), "greet:x"]) == 1
    assert capsys.readouterr().err.startswith("dx: ")


def test_cli_missing_file_and_bad_extension(tmp_path, capsys):
    assert main(["outline", str(tmp_path / "Nope.java")]) == 1
    assert capsys.readouterr().err.startswith("dx: ")
    other = tmp_path / "notes.txt"
    other.write_text("x")
    assert main(["outline", str(other)]) == 1
    assert capsys.readouterr().err.startswith("dx: ")


def test_closed_pipe_exits_quietly(tmp_path):
    methods = "".join(f"    public int method{i}(int x) {{\n        return x;\n    }}\n" for i in range(4000))
    f = tmp_path / "Big.java"
    f.write_text("public class Big {\n" + methods + "}\n", encoding="utf-8")
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; from dxit.cli import main; sys.exit(main())", "outline", str(f)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:  # closes the stderr pipe on exit
        proc.stdout.readline()
        proc.stdout.close()
        stderr = proc.stderr.read()
        assert proc.wait(timeout=30) == 0
    assert stderr == b""


def test_write_failure_is_reported(tmp_repo, capsys, monkeypatch):
    class FullDisk:
        def reconfigure(self, **kwargs):
            pass

        def write(self, text):
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self):
            pass

        def fileno(self):
            raise OSError("no fd")

    monkeypatch.setattr(sys, "stdout", FullDisk())
    assert main(["outline", str(tmp_repo / "src" / "Sample.java")]) == 1
    assert capsys.readouterr().err == "dx: cannot write output: No space left on device\n"


def test_large_file_under_three_seconds(tmp_path, capsys):
    methods = "".join(
        f"    public int m{i}(int x) {{\n        int y = x + {i};\n        y++;\n        return y;\n    }}\n"
        for i in range(4000)
    )
    f = tmp_path / "Big.java"
    f.write_text("public class Big {\n" + methods + "}\n", encoding="utf-8")
    start = time.perf_counter()
    assert main(["outline", str(f)]) == 0
    assert time.perf_counter() - start < 3
    assert capsys.readouterr().out.count("\n") == 4002


def test_unreadable_file_is_one_line_error(tmp_repo, capsys, monkeypatch):
    target = tmp_repo / "src" / "Sample.java"
    real = Path.read_bytes

    def deny(self):
        if self.name == "Sample.java":
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", deny)
    assert main(["outline", str(target)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "dx: cannot read src/Sample.java: Permission denied\n"


def test_parser_failure_is_one_line_error(tmp_repo, capsys, monkeypatch):
    import dxit.cache as cache

    def boom(data):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(cache, "parse_java", boom)
    assert main(["outline", str(tmp_repo / "src" / "Sample.java")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "dx: cannot parse src/Sample.java: parser exploded\n"


def test_slice_reads_the_file_once(tmp_repo, capsys, monkeypatch):
    target = tmp_repo / "src" / "Sample.java"
    real = Path.read_bytes
    reads = []

    def counting(self):
        if self.name == "Sample.java":
            reads.append(self)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", counting)
    assert main(["slice", str(target), "greet:29"]) == 0
    assert len(reads) == 1


@pytest.mark.slow
def test_cache_hit_does_not_import_tree_sitter(tmp_repo):
    code = (
        "import sys\n"
        "from dxit.cli import main\n"
        "main(['outline', sys.argv[1]])\n"
        "print('tree_sitter' in sys.modules)\n"
    )
    f = str(tmp_repo / "src" / "Sample.java")
    first = subprocess.run([sys.executable, "-c", code, f], capture_output=True, text=True)
    assert first.stdout.splitlines()[-1] == "True"  # a miss has to parse
    second = subprocess.run([sys.executable, "-c", code, f], capture_output=True, text=True)
    assert second.stdout.splitlines()[-1] == "False"  # a hit loads no parser


@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")  # dxit.cli is already imported here
@pytest.mark.parametrize("module", ["dxit", "dxit.cli"])
def test_python_dash_m_runs_the_command_line(module, monkeypatch, capsys):
    import runpy

    monkeypatch.setattr("sys.argv", ["dx", "--help"])
    with pytest.raises(SystemExit) as ei:
        runpy.run_module(module, run_name="__main__")
    assert ei.value.code == 0
    assert "outline" in capsys.readouterr().out
