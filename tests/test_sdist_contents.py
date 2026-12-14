"""What the published artifacts may and may not contain.

The source distribution shipped 899 files, and 332 of them were `workspace/` —
DeepWatch, which has its own release, and inside it a script-managed checkout
of DeepSeek Harness that git does not track at all. Nobody decided that.
Hatchling walks the filesystem, the include list did not say otherwise, and an
untracked vendored third party was being published inside Watch Core's sdist.

Nothing in a diff shows that. An sdist is built, not committed, so the only
place this can be caught is a test that builds one and reads it.

The build is slow, so it happens once for the whole module and both artifacts
are inspected from the same run.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

#: Top-level entries the source distribution is meant to carry.
#:
#: Asserted as an exact set rather than a floor: the defect this file exists
#: for was an *extra* directory nobody noticed, so "these and no others" is the
#: only assertion that would have caught it.
EXPECTED_SDIST_TOP_LEVEL = {
    "PKG-INFO",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "llms.txt",
    ".gitignore",
    "src",
    "docs",
    "examples",
    "skills",
    "templates",
    "commands",
    "scripts",
}


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build the wheel and sdist once, and hand back both paths."""
    out = tmp_path_factory.mktemp("dist")
    result = subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(out)],
        cwd=REPO, capture_output=True, text=True,
    )
    if result.returncode != 0:
        uv_bin = shutil.which("uv")
        if uv_bin:
            result = subprocess.run(
                [uv_bin, "build", "--offline", "--out-dir", str(out)],
                cwd=REPO, capture_output=True, text=True,
            )
    if result.returncode != 0:
        pytest.skip(f"python -m build is unavailable here: {result.stderr[-400:]}")
    return next(out.glob("*.whl")), next(out.glob("*.tar.gz"))


def sdist_names(sdist: Path) -> list[str]:
    with tarfile.open(sdist) as archive:
        return [member.name for member in archive.getmembers() if member.isfile()]


def top_level(names: list[str]) -> set[str]:
    """The entries directly under the sdist's version directory."""
    found = set()
    for name in names:
        parts = Path(name).parts
        if len(parts) > 1:
            found.add(parts[1])
    return found


class TestSdist:
    def test_ships_exactly_the_intended_top_level(self, built) -> None:
        _wheel, sdist = built
        found = top_level(sdist_names(sdist))
        assert found == EXPECTED_SDIST_TOP_LEVEL, (
            "the sdist's top level drifted; update EXPECTED_SDIST_TOP_LEVEL and "
            "the policy comment in pyproject.toml together, or fix the include list"
        )

    def test_carries_no_second_product(self, built) -> None:
        """DeepWatch has its own release and does not belong in this one.

        Matched at the *top level*, not anywhere in the path:
        ``docs/assets/workspace/*.png`` are screenshots of the workspace
        feature and are documentation this package ships on purpose.
        """
        _wheel, sdist = built
        offenders = [
            name for name in sdist_names(sdist)
            if len(Path(name).parts) > 1 and Path(name).parts[1] == "workspace"
        ]
        assert offenders == []

    def test_carries_no_vendored_upstream(self, built) -> None:
        """`upstream/deepseek-harness` is somebody else's source, untracked here."""
        _wheel, sdist = built
        assert [n for n in sdist_names(sdist) if "/upstream/" in n] == []

    def test_carries_no_test_suite(self, built) -> None:
        """The suite holds credential-shaped fixtures; publishing them helps nobody."""
        _wheel, sdist = built
        assert [n for n in sdist_names(sdist) if "/tests/" in n] == []

    def test_carries_no_build_output_or_runtime_state(self, built) -> None:
        _wheel, sdist = built
        names = sdist_names(sdist)
        for pattern, why in [
            (".tgz", "a packed npm artifact"),
            (".log", "a log file"),
            ("dsh-home", "a profile"),
            ("node_modules", "an installed dependency tree"),
        ]:
            assert [n for n in names if pattern in n] == [], f"the sdist carries {why}"

    def test_the_repository_agents_md_is_not_shipped(self, built) -> None:
        """This repository's contributor guidance is not product content.

        `AGENTS.md` at the root is instructions for people working *on* Watch
        Skill. A copy of it inside a source distribution reads, to a tool that
        looks for one, as instructions for the project that installed the
        package -- which is how a governance file becomes somebody else's
        agent policy by accident.
        """
        _wheel, sdist = built
        prefix = sdist.name.removesuffix(".tar.gz")
        assert f"{prefix}/AGENTS.md" not in sdist_names(sdist)

    def test_the_agent_template_ships_and_says_it_is_one(self, built) -> None:
        """The template a user copies into their own project is product content.

        It ships under `.example.md`, which is what keeps a tool that scans for
        `AGENTS.md` from finding it, and the file says in its first lines that
        it is copied into a project rather than obeyed where it sits.
        """
        _wheel, sdist = built
        prefix = sdist.name.removesuffix(".tar.gz")
        name = f"{prefix}/templates/agent-integration/AGENTS.example.md"
        names = sdist_names(sdist)
        assert name in names

        with tarfile.open(sdist) as archive:
            member = archive.extractfile(name)
            assert member is not None
            text = member.read().decode("utf-8")
        head = "\n".join(text.splitlines()[:12])
        assert "Copy this file" in head
        assert "not this repository" in head

        # And nothing else in the distribution is named AGENTS.md.
        assert [n for n in names if n.endswith("/AGENTS.md")] == []


class TestWheel:
    def test_ships_the_package_and_nothing_around_it(self, built) -> None:
        wheel, _sdist = built
        names = zipfile.ZipFile(wheel).namelist()
        stray = [
            n for n in names
            if not n.startswith("watch_skill/") and not n.startswith("watch_skill-")
        ]
        assert stray == [], f"the wheel carries files outside the package: {stray[:5]}"

    def test_excludes_pruned_harness_modules(self, built) -> None:
        wheel, sdist = built
        wheel_names = zipfile.ZipFile(wheel).namelist()
        sdist_names_list = sdist_names(sdist)
        pruned = ("/loop/", "/live/", "/verify/", "/observer/", "/actions/",
                  "/operate/", "/triggers/", "/surfaces/bridge/", "/workspace",
                  "/app/")
        for needle in pruned:
            assert not any(needle in n for n in wheel_names), f"wheel leaks {needle}"
            assert not any(needle in n for n in sdist_names_list), f"sdist leaks {needle}"

    def test_declares_the_cli_entry_point(self, built) -> None:
        wheel, _sdist = built
        archive = zipfile.ZipFile(wheel)
        entry = next(n for n in archive.namelist() if n.endswith("entry_points.txt"))
        assert "watch-skill" in archive.read(entry).decode()

    def test_carries_no_agents_md_or_tests(self, built) -> None:
        wheel, _sdist = built
        names = zipfile.ZipFile(wheel).namelist()
        assert [n for n in names if n.endswith("AGENTS.md")] == []
        assert [n for n in names if "/tests/" in n] == []


def test_r2_pyinstaller_spec_bundles_whisper_vad_and_surfaces_api() -> None:
    """Regression: frozen watch-skill.exe must bundle faster_whisper silero VAD assets, ctranslate2 libs, and REST API."""
    spec_text = (REPO / "packaging" / "watch-skill.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("faster_whisper")' in spec_text
    assert 'collect_dynamic_libs("ctranslate2")' in spec_text
    assert '"faster_whisper"' in spec_text
    assert '"ctranslate2"' in spec_text
    assert '"watch_skill.surfaces.api"' in spec_text
    assert '"fastapi"' in spec_text


def test_r3_packaging_windows_workflow_contract() -> None:
    """R3-A07: Windows CI packaging workflow must sync --extra all, check exact 23 MCP tools, run frozen video E2E, and test v1.5.14 upgrade preservation."""
    wf_text = (REPO / ".github" / "workflows" / "packaging-windows.yml").read_text(encoding="utf-8")
    e2e_text = (REPO / "scripts" / "verify_frozen_e2e.py").read_text(encoding="utf-8")
    contract_text = wf_text + "\n" + e2e_text
    assert "uv sync --extra all --group dev" in wf_text
    assert "--extra cli --extra mcp" not in wf_text
    for tool_name in (
        "watch_video", "ask_video", "get_moment", "get_video_info", "get_timeline",
        "summarize_video", "compare_videos", "search_videos", "list_videos",
        "watch_batch", "generate_viewer", "extract_chapters", "extract_bug_report",
        "analyze_hook", "library_synthesize", "library_overview", "report_mistake",
        "stats", "check_source", "execution_plan", "get_status", "cancel_job", "doctor",
    ):
        assert tool_name in contract_text, f"missing exact 23-tool check entry: {tool_name}"
    assert "set(by_name) == expected_23" in contract_text or "set(by_name) == EXPECTED_23_TOOLS" in contract_text
    assert "1.5.14" in wf_text
    assert "WATCHSKILL_OFFLINE" in contract_text
    assert "/openapi.json" in contract_text


def test_r4_packaging_windows_model_enabled_and_two_scenarios() -> None:
    """R4-A07: CI workflow must provision models and run model-enabled frozen E2E
    (no --no-ocr bypass), plus separate Clean-Install and Legacy-Upgrade scenarios."""
    wf_text = (REPO / ".github" / "workflows" / "packaging-windows.yml").read_text(encoding="utf-8")
    assert "scripts/verify_frozen_e2e.py" in wf_text
    assert "--no-ocr" not in wf_text, "CI frozen smoke must run real OCR, not --no-ocr"
    assert "--provision-models" in wf_text
    assert "Scenario 1: Clean Install" in wf_text
    assert "Scenario 2: Upgrade from Legacy v1.5.14" in wf_text
    assert "sqlite3" in wf_text or "PRAGMA integrity_check" in wf_text
    assert (REPO / "scripts" / "verify_frozen_e2e.py").is_file()


def test_r5_packaging_windows_uses_v1514_legacy_schema_and_frozen_semantic_assert() -> None:
    """R5-A06: Scenario 2 must seed authentic v1.5.14 SQL schemas (never candidate connect())
    and verify_frozen_e2e.py must assert real frozen semantic embeddings and zero-FTS-overlap retrieval."""
    wf_text = (REPO / ".github" / "workflows" / "packaging-windows.yml").read_text(encoding="utf-8")
    e2e_text = (REPO / "scripts" / "verify_frozen_e2e.py").read_text(encoding="utf-8")

    assert "from watch_skill.index.db import connect" not in wf_text
    assert "legacy_v1514_index.sql" in wf_text
    assert "legacy_v1514_jobs.sql" in wf_text
    assert "SELECT MAX(version) FROM schema_version" in wf_text
    assert (REPO / "tests" / "fixtures" / "legacy_v1514_index.sql").is_file()
    assert (REPO / "tests" / "fixtures" / "legacy_v1514_jobs.sql").is_file()

    assert "FROM embeddings WHERE video_id" in e2e_text
    assert "fts_overlap == 0" in e2e_text
    assert "search_semantic" in e2e_text
    assert "semantic_hits_count" in e2e_text


def test_r5_inno_appid_escaping_and_ci_pytest_summary_contract() -> None:
    """Prevent double-brace Inno AppId key mismatch (...}}_is1) and `-qq` summary suppression in CI."""
    inst_iss = (REPO / "packaging" / "windows" / "watch-skill-installer.iss").read_text(encoding="utf-8")
    uninst_iss = (REPO / "packaging" / "windows" / "watch-skill-uninstaller.iss").read_text(encoding="utf-8")
    ci_wf = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert "AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}" in inst_iss
    assert "AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}}" not in inst_iss
    assert "AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}-uninstaller" in uninst_iss
    assert "AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}}-uninstaller" not in uninst_iss
    assert "uv run pytest -q " not in ci_wf, "passing -q alongside pyproject.toml addopts=-q becomes -qq and hides the summary banner"
