from computer.web import extract_readable_text, open_url, web_fetch


def test_extract_readable_text_strips_scripts_and_styles() -> None:
    html = """
    <html>
      <head><style>body { color: red; }</style><script>alert(1)</script></head>
      <body><h1>Noticias</h1><p>El precio actual es 950.</p></body>
    </html>
    """
    text = extract_readable_text(html)
    assert "Noticias" in text
    assert "950" in text
    assert "alert" not in text
    assert "color: red" not in text


def test_web_fetch_and_open_url_validate_scheme() -> None:
    assert "URL inválida" in web_fetch("file:///etc/passwd")
    assert "URL inválida" in open_url("javascript:alert(1)", dry_run=True)
    assert "[simulación] open_url('https://example.com')" == open_url(
        "https://example.com", dry_run=True
    )
