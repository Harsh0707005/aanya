from pathlib import Path

from orchestrator.tools.word_count_file import _word_count_file


def test_word_count_known_content(tmp_path: Path):
    f = tmp_path / "sample.txt"
    f.write_text("hello world\nfoo bar baz\n")
    result = _word_count_file(str(f))
    assert "5 words" in result
    assert "2 lines" in result
    assert "24 characters" in result
    assert str(f) in result


def test_empty_file(tmp_path: Path):
    f = tmp_path / "empty.txt"
    f.write_text("")
    result = _word_count_file(str(f))
    assert result == f"{f}: 0 lines, 0 words, 0 characters"


def test_file_not_found():
    result = _word_count_file("/nonexistent/path/to/file_xyz.txt")
    assert result.startswith("Error: file not found:")


def test_directory_error(tmp_path: Path):
    result = _word_count_file(str(tmp_path))
    assert "is a directory, not a file" in result
    assert result.startswith("Error:")
