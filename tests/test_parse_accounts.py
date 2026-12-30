"""Tests for parse_accounts comment/blank-line handling in book.py and gui.py."""
import pathlib
import tempfile
import unittest

import book
import gui


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class ParseAccountsTests(unittest.TestCase):
    def test_skips_blank_and_hash_comment_lines(self):
        sample = '\n'.join([
            '# 顶部说明，包含中文逗号和英文逗号, 不应被解析',
            '   # 前导空格注释: 账号99:fake_u 密码:fake_p',
            '',
            '   ',
            '账号1:demo_u1  密码:demo_p1',
            '# 注释掉的逗号行: demo_x,demo_y',
            'demo_u2,demo_p2',
            'demo_u3，demo_p3',
            'demo_u4\tdemo_p4',
            '# 尾部注释\t带制表符',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'accounts.txt'
            path.write_text(sample, encoding='utf-8-sig')
            expected_tuples = [
                ('demo_u1', 'demo_p1'),
                ('demo_u2', 'demo_p2'),
                ('demo_u3', 'demo_p3'),
                ('demo_u4', 'demo_p4'),
            ]
            expected_dicts = [{'user': u, 'pw': p} for u, p in expected_tuples]
            self.assertEqual(book.parse_accounts(path), expected_tuples)
            self.assertEqual(gui.parse_accounts(path), expected_dicts)

    def test_accounts_example_file_parses_cleanly(self):
        example_path = REPO_ROOT / 'accounts.example.txt'
        self.assertTrue(example_path.is_file())
        expected_tuples = [
            ('你的学号1', '你的密码1'),
            ('你的学号2', '你的密码2'),
        ]
        expected_dicts = [{'user': u, 'pw': p} for u, p in expected_tuples]
        self.assertEqual(book.parse_accounts(example_path), expected_tuples)
        self.assertEqual(gui.parse_accounts(example_path), expected_dicts)


if __name__ == '__main__':
    unittest.main()
