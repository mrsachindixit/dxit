import os
import shutil
import tempfile
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def user_cache_folder(factory, fallback=tempfile.mkdtemp) -> Path:
    """A writable folder for dx's per-user cache: one under pytest's base temp folder; when that cannot be written
    (a shared or read-only temp folder), one made by ``fallback`` (the system temp folder); when neither can be,
    the session is skipped with a message that names ``--basetemp``."""
    try:
        return Path(factory.mktemp("user-cache"))
    except OSError as first:
        try:
            return Path(fallback(prefix="dixit-user-cache-"))
        except OSError as second:
            pytest.skip(f"no writable temp folder ({first}; {second}): run pytest with --basetemp=<a folder you can "
                        "write>")


@pytest.fixture(autouse=True, scope="session")
def _user_cache(tmp_path_factory):
    """dx's per-user cache (where javap was found) points into a temp folder for the whole run."""
    folder = user_cache_folder(tmp_path_factory)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("LOCALAPPDATA", str(folder))
        mp.setenv("XDG_CACHE_HOME", str(folder))
        yield folder


@pytest.fixture(autouse=True, scope="session")
def _stats_off():
    """The savings meter (dxit.stats) stays off in tests unless DXIT_STATS is set when pytest starts
    (`DXIT_STATS=1 uv run pytest -q` runs the whole suite with it on). tests/test_stats.py switches it on."""
    if "DXIT_STATS" in os.environ or "DIXIT_STATS" in os.environ:
        yield
        return
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("DIXIT_STATS", raising=False)
        mp.setenv("DXIT_STATS", "0")
        yield


@pytest.fixture
def tmp_repo(tmp_path):
    """A temp directory with an empty .git directory and src/Sample.java."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    shutil.copy(FIXTURES / "Sample.java", tmp_path / "src" / "Sample.java")
    return tmp_path


SAMPLE_OUTLINE_BODY = """\
public class Sample<T> implements Runnable  L8-L59
  public static final String EMPTY  L9
  private int a  L10
  private int b  L10
  static {}  L12-L14
  public Sample()  L16-L17
  @Deprecated public String greet(String name) throws IllegalStateException  L20-L27
  public String greet(String name, int times)  L29-L31
  public void run()  L33-L35
  interface Shape  L37-L43
    double area()  L38
    default String label()  L40-L42
  enum Color  L45-L51
    RED  L46
    GREEN  L46
    Color pick()  L48-L50
  record Point(int x, int y)  L53-L54
  @interface Tag  L56-L58
    String value()  L57
"""


def expected_sample_outline(path: str, origin: str = "fresh") -> str:
    return f"# {path}  59 lines  syntax  {origin}\n" + SAMPLE_OUTLINE_BODY


EXPECTED_OUTLINE = expected_sample_outline("P")  # the same outline under the header path "P"
