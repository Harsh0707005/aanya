from orchestrator.tools.base64_codec import _base64_codec


def test_encode_hello():
    assert _base64_codec(operation="encode", text="hello") == "aGVsbG8="


def test_decode_hello():
    assert _base64_codec(operation="decode", text="aGVsbG8=") == "hello"


def test_empty_string_roundtrip():
    assert _base64_codec(operation="encode", text="") == ""
    assert _base64_codec(operation="decode", text="") == ""


def test_preserves_whitespace():
    encoded = _base64_codec(operation="encode", text="  hi  ")
    assert encoded == "ICBoaSAg"
    assert _base64_codec(operation="decode", text=encoded) == "  hi  "


def test_invalid_operation():
    result = _base64_codec(operation="compress", text="hello")
    assert result == "ERROR: invalid operation - must be 'encode' or 'decode'"


def test_invalid_base64():
    result = _base64_codec(operation="decode", text="!!!not-base64!!!")
    assert result.startswith("ERROR: ")


def test_url_safe_chars_rejected():
    result = _base64_codec(operation="decode", text="aGVsbG8_")
    assert result.startswith("ERROR: ")
    assert "URL-safe" in result or "-" in result or "_" in result


def test_binary_decode():
    # Base64 for bytes that are not valid UTF-8: b"\xff\xfe"
    result = _base64_codec(operation="decode", text="//4=")
    assert result.startswith("binary (hex): ")
    assert "fffe" in result
