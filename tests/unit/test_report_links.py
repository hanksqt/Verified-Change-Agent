"""vca-report links: every relative link and image in README.md and docs/*.md resolves."""

from pathlib import Path

from typer.testing import CliRunner

from vca.report import links
from vca.report.build import app

REPO = Path(__file__).resolve().parents[2]


def repo(tmp_path: Path, readme: str, **docs: str) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# A\n")
    (tmp_path / "README.md").write_text(readme)
    for name, text in docs.items():
        (tmp_path / "docs" / f"{name}.md").write_text(text)
    return tmp_path


def test_a_missing_file_or_image_is_named_with_its_line(tmp_path):
    root = repo(tmp_path, "# R\n\n[ok](docs/a.md) and [gone](docs/missing.md)\n"
                          "![demo](docs/img/none.svg)\n[part](docs/a.md#top)\n"
                          "[also gone](docs/b.md#x)\n")  # fmt: skip
    assert links.broken(root) == [
        "README.md:3: docs/missing.md",
        "README.md:4: docs/img/none.svg",
        "README.md:6: docs/b.md#x",
    ]


def test_web_links_anchors_and_code_are_not_followed(tmp_path):
    readme = "[w](https://example.invalid/none) [m](mailto:a@b.invalid)\n[here](#top)\n"
    root = repo(tmp_path, readme + "`[i](inline.md)`\n\n```bash\n[c](fenced.md)\n```\n")
    assert links.broken(root) == []


def test_a_link_in_docs_is_relative_to_its_own_folder_and_may_wrap(tmp_path):
    root = repo(tmp_path, "# R\n", x="[a](a.md) [up](../README.md) [the\nwrong one](docs/a.md)\n")
    assert links.broken(root) == ["docs/x.md:1: docs/a.md"]


def test_vca_report_links_exits_1_and_names_each_broken_link(tmp_path, monkeypatch):
    monkeypatch.chdir(repo(tmp_path, "[gone](nowhere.md)\n"))
    result = CliRunner().invoke(app, ["links"])
    assert result.exit_code == 1 and "README.md:1: nowhere.md" in result.output
    (tmp_path / "nowhere.md").write_text("")
    result = CliRunner().invoke(app, ["links"])
    assert result.exit_code == 0 and "2 documents" in result.output


def test_the_repo_docs_have_no_broken_link():
    assert links.broken(REPO) == []
