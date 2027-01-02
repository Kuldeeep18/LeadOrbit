import unittest

from campaigns.email_rendering import _sanitize_inline_style, safe_preview_html


class InlineCssSanitizerSecurityTests(unittest.TestCase):
    def test_blocks_comment_split_tokens(self):
        cases = [
            "background: url/**/(https://tracker.test/comment.gif)",
            "background: u/*x*/rl(https://tracker.test/mid.gif)",
            "width: ex/*a*/pression(alert(1))",
            "background: image/*split*/-set('https://tracker.test/a.png' 1x)",
            "@im/*c*/port 'https://tracker.test/evil.css'",
            "behav/*c*/ior: url(evil.htc)",
        ]
        for style in cases:
            with self.subTest(style=style):
                self.assertEqual(_sanitize_inline_style(style), "")

    def test_blocks_css_hex_and_character_escapes(self):
        cases = [
            r"list-style: \75rl(https://tracker.test/hex.gif)",
            r"list-style: \000075 rl(https://tracker.test/padded.gif)",
            r"background: \u\r\l(https://tracker.test/char.gif)",
            r"content: \69 mage-set('https://tracker.test/set.png' 1x)",
            r"background: -webkit-\69 mage-set('https://tracker.test/wk.png' 1x)",
            r"\40 import 'https://tracker.test/evil.css'",
            r"behavior\: something",
            r"-moz-\62 inding: something",
        ]
        for style in cases:
            with self.subTest(style=style):
                self.assertEqual(_sanitize_inline_style(style), "")

    def test_blocks_image_set_and_vendor_prefixed_variants(self):
        cases = [
            "content: image-set('https://tracker.test/set.png' 1x)",
            "background-image: -webkit-image-set(url(https://tracker.test/a.png) 1x)",
            "background-image: -webkit-image-set('https://tracker.test/a.png' 1x)",
        ]
        for style in cases:
            with self.subTest(style=style):
                self.assertEqual(_sanitize_inline_style(style), "")

    def test_blocks_unclosed_css_comments(self):
        self.assertEqual(_sanitize_inline_style("/* unclosed comment"), "")
        self.assertEqual(
            _sanitize_inline_style("color: #111; /* unclosed; background: url(https://tracker.test/x.gif)"),
            "color: #111",
        )

    def test_preserves_benign_declarations_and_closed_comments(self):
        style = (
            "color: /* brand */ #111; "
            "background: url/**/(https://tracker.test/comment.gif); "
            r"list-style: \75rl(https://tracker.test/hex.gif); "
            "content: '/* safe literal */'; "
            "font-weight: bold"
        )
        self.assertEqual(
            _sanitize_inline_style(style),
            "color: /* brand */ #111; content: '/* safe literal */'; font-weight: bold",
        )

    def test_safe_preview_html_strips_obfuscated_inline_styles(self):
        html = (
            '<div style="color: #222; background: url/**/(https://tracker.test/c.gif); '
            r'list-style: \75rl(https://tracker.test/h.gif); '
            "content: image-set('https://tracker.test/s.png' 1x)\">"
            '<p style="/* unclosed comment">Hello</p>'
            '</div>'
        )
        preview = safe_preview_html(html)
        self.assertIn("color: #222", preview)
        self.assertNotIn("tracker.test", preview)
        self.assertNotIn("image-set", preview)
        self.assertNotIn("unclosed comment", preview)
        self.assertIn("<p>Hello</p>", preview)

    def test_blocks_escaped_slash_and_newline_string_breakout_bypasses(self):
        escaped_slash = r"a: \/*; background: \75rl(https://t.test/x.gif); b: */"
        sanitized_slash = _sanitize_inline_style(escaped_slash)
        self.assertNotIn("t.test", sanitized_slash)
        self.assertNotIn(r"\75rl", sanitized_slash)

        newline_breakout = "a: 'x\ny'/*'; background: \\75rl(https://t.test/y.gif); b: */"
        sanitized_newline = _sanitize_inline_style(newline_breakout)
        self.assertNotIn("t.test", sanitized_newline)
        self.assertNotIn(r"\75rl", sanitized_newline)


if __name__ == "__main__":
    unittest.main()
