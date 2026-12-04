# -*- coding: utf-8 -*-
"""preflight の境界を確かめる回帰テスト（Python 標準ライブラリのみ）。

    python -m unittest discover -s tests -v
    python tests/test_preflight.py
    python tests/test_preflight.py --fixture-root <書き込み可能なディレクトリ>

各テストは使い捨ての git リポジトリを組み立て、そこへ合成ファイルを置いて preflight を実行する。
**このリポジトリの追跡ファイルには、検査対象になる危険な文字列を置かない。** 検出させたい文字列は
実行時に組み立てる（下の `windows_user_path` を参照）。実在の氏名・ID・秘密情報・端末パスは使わない。

## fixture の作成先

既定は標準の一時ディレクトリ。標準の一時ディレクトリへ書けない実行環境では、書き込み可能な場所を
次のいずれかで指定する。

- 環境変数 `PREFLIGHT_FIXTURE_ROOT`（`unittest discover` でも効く）
- `--fixture-root <dir>`（このファイルを直接実行するとき）

指定先が存在しない・書き込めない場合は、設定すべき内容を示して停止する。
生成物は**その実行が作った一意な子ディレクトリの中だけ**に作り、後片付けもその子だけを対象にする。
"""
from __future__ import annotations

import atexit
import hashlib
import io
import json
import pathlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

# Windows の既定コードページに関係なく、設定案内と unittest の失敗表示を読める形にする。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREFLIGHT = os.path.join(REPO_ROOT, "skills", "git-publish", "scripts", "preflight.py")
POLICY = os.path.join(REPO_ROOT, "config", "policy.json")

SYNTHETIC_AUTHOR = "Synthetic Reviewer"
SYNTHETIC_EMAIL = "synthetic.reviewer@example.com"

from fixture_root import (FIXTURE_ROOT_ENV, make_unique_directory, remove_tree,
                          resolve_fixture_root, session_dir)


def conversational_phrase() -> str:
    """会話文脈（C01）に一致する語を実行時に組み立てる。

    リテラルで書くとこのテストファイル自身が C01 に一致する。`windows_user_path` と同じ理由で、
    検出させたい文字列は追跡ファイルへ置かない。
    """
    return chr(0x4ECA) + chr(0x56DE)


def synthetic_access_key() -> str:
    """S02（アクセスキーの形）に一致する合成の文字列を実行時に組み立てる。実在のキーではない。"""
    return "AK" + "IA" + "Z" * 16


def windows_user_path(user: str) -> str:
    """`C:\\Users\\<user>\\work` 相当の文字列を実行時に組み立てる。

    リテラルで書くとこのテストファイル自身が L01 に一致してしまうため、分割して連結する。
    """
    return "C:" + chr(92) + "Users" + chr(92) + user + chr(92) + "work" + chr(92) + "note.md"


class Repo:
    """使い捨ての git リポジトリ。"""

    def __init__(self, author: str = SYNTHETIC_AUTHOR, email: str = SYNTHETIC_EMAIL):
        # git リポジトリとレシートは、この実行の fixture root 配下だけに作る。
        self.base = make_unique_directory(session_dir(), "case-")
        self.path = os.path.join(self.base, "repo")
        self.receipts = os.path.join(self.base, "receipts")
        os.makedirs(self.path)
        os.makedirs(self.receipts)
        self.git("init", "-q")
        self.git("config", "user.name", author)
        self.git("config", "user.email", email)
        # 検査対象になるリポジトリ形状の要件（README / .gitignore）は満たしておく。
        self.write("README.md", "# fixture\n\n合成データのみ。\n")
        self.write(".gitignore", "receipts/\n")
        # check_repo_shape は追跡ファイルを見るため、書くだけでなく stage する。
        self.stage("README.md", ".gitignore")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", self.path, *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def write(self, rel: str, text: str):
        full = os.path.join(self.path, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def stage(self, *rels):
        self.git("add", "--", *rels)

    def commit(self, message: str = "base"):
        p = self.git("commit", "-q", "-m", message)
        assert p.returncode == 0, p.stderr.decode("utf-8", "replace")

    def run(self, scope: str = "staged", policy: str | None = None):
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.path, "--scope", scope,
             "--json", "--policy", policy or POLICY, "--receipt-dir", self.receipts],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out = p.stdout.decode("utf-8", "replace")
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise AssertionError(
                "preflight が JSON を返さなかった\nexit=%d\nstdout=%s\nstderr=%s"
                % (p.returncode, out[:2000], p.stderr.decode("utf-8", "replace")[:2000])
            )
        return p.returncode, data

    def close(self):
        # 後片付けは、このテストが作った一意な子ディレクトリだけを対象にする。
        remove_tree(self.base)


def load_policy():
    """検査が実際に読む設定を、テストからも同じ経路で読む。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    with (root / "config" / "policy.json").open(encoding="utf-8") as handle:
        return json.load(handle)


def rules(data, severity):
    return sorted({f["rule"] for f in data["findings"] if f["severity"] == severity})


class PreflightBoundaryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 作成先の問題は、検査ロジックの判定前に、対処が分かる形で報告する。
        # skip にはしない（設定すれば直るものを、通ったように見せない）。
        cls.fixture_root = session_dir()

    def setUp(self):
        self.assertTrue(os.path.exists(PREFLIGHT), "preflight.py が無い: %s" % PREFLIGHT)
        self.assertTrue(os.path.exists(POLICY), "policy.json が無い: %s" % POLICY)
        self.repo = Repo()
        self.addCleanup(self.repo.close)

    # --- 0. policy の読む順：--policy → 環境変数 → 同梱 ----------------------
    def run_without_policy_flag(self, env_policy):
        env = {k: v for k, v in os.environ.items() if k != "GIT_PUBLISH_POLICY"}
        if env_policy is not None:
            env["GIT_PUBLISH_POLICY"] = env_policy
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--scope", "staged",
             "--json", "--receipt-dir", self.repo.receipts],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        return json.loads(p.stdout.decode("utf-8", "replace"))

    def test_environment_policy_wins_over_bundled_default(self):
        """リポジトリを丸ごと取り出して動かしても、環境変数で渡した policy が効く。

        同梱の config/policy.json がこの検査の隣にある状態（このリポジトリの中から動かす）で確かめる。
        """
        org = os.path.join(self.repo.path, "org-policy.json")
        shutil.copyfile(POLICY, org)
        data = self.run_without_policy_flag(org)
        self.assertEqual(os.path.normcase(data["policy"]["path"]), os.path.normcase(os.path.abspath(org)))
        with open(org, "rb") as f:
            raw = f.read()
        self.assertEqual(data["policy"]["sha256"], hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest())
        crlf = os.path.join(self.repo.path, "org-policy-crlf.json")
        with open(crlf, "wb") as f:
            f.write(raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        self.assertEqual(self.run_without_policy_flag(crlf)["policy"]["sha256"], data["policy"]["sha256"],
                         "改行の違いで設定の SHA-256 が変わると、手元と CI の結果を突き合わせられない")

    def test_bundled_default_is_used_without_environment(self):
        data = self.run_without_policy_flag(None)
        self.assertEqual(os.path.normcase(data["policy"]["path"]), os.path.normcase(os.path.abspath(POLICY)))

    def test_checker_revision_is_reported(self):
        data = self.run_without_policy_flag(None)
        self.assertRegex(data["checker"], r"^([0-9a-f]{40,64}|unknown)$")

    # --- 1. 組織アカウントは通り、合成の個人著者名は BLOCK -------------------
    def test_allowlisted_organization_account_passes(self):
        """許可リストの**仕組み**を検査する。同梱する設定の中身には依存しない。

        既定の設定は許可リストを空にしてある（利用者が自分の組織を足す）。
        同梱値を前提にすると、既定を空にした時点でこの検査が壊れる。
        """
        account = "example-org-" + uuid.uuid4().hex[:8]
        with open(POLICY, encoding="utf-8") as f:
            policy = json.load(f)
        policy["organization_accounts"] = [{
            "identifier": account,
            "kind": "github-organization",
            "reason": "テストが組み立てた合成の組織アカウント",
        }]
        path = os.path.join(self.repo.path, "policy-with-allowlist.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(policy, f, ensure_ascii=False)
        self.repo.write(
            "docs/ledger.md",
            "# 台帳\n\n所有は %s である。remote も同じ所有者を指す。\n" % account,
        )
        self.repo.stage("docs/ledger.md")
        code, data = self.repo.run(policy=path)
        self.assertNotIn("P04", rules(data, "BLOCK"),
                         "許可済みの組織アカウントが BLOCK された: %s" % rules(data, "BLOCK"))
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_personal_author_name_blocks(self):
        # 著者名は git の設定から拾われる。本文に同じ名前があれば P04。
        self.repo.write(
            "docs/notes.md",
            "# 記録\n\n%s が確認した。\n" % SYNTHETIC_AUTHOR,
        )
        self.repo.stage("docs/notes.md")
        code, data = self.repo.run()
        self.assertIn("P04", rules(data, "BLOCK"),
                      "合成の個人著者名が BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    def _commit_through_platform(self, author, email):
        """GitHub の画面でマージしたときと同じ署名（コミッターが GitHub）でコミットする。"""
        env = dict(os.environ,
                   GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME="GitHub", GIT_COMMITTER_EMAIL="noreply@github.com")
        p = subprocess.run(["git", "-C", self.repo.path, "commit", "-q", "-m", "merge"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))

    def test_platform_committer_is_not_a_person(self):
        """コミッターの「GitHub <noreply@github.com>」で BLOCK しない。

        画面・API でのマージはコミッターをこの署名にする。照合に入れると「GitHub」と書いた文書が
        すべて P04 になり、メールの前半の「noreply」も同じように当たる。署名のアドレスそのものも
        人のアドレス（P01）として扱わない。
        """
        self._commit_through_platform(SYNTHETIC_AUTHOR, SYNTHETIC_EMAIL)
        self.repo.write(
            "docs/review.md",
            "# 手順\n\nGitHub の画面でマージすると、コミッターは GitHub <noreply@github.com> になる。\n",
        )
        self.repo.stage("docs/review.md")
        code, data = self.repo.run()
        self.assertNotIn("P04", rules(data, "BLOCK"),
                         "ホスティング側の署名が BLOCK された: %s" % data["findings"])
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_bare_noreply_local_part_is_not_a_person(self):
        """著者のアドレスの前半が「noreply」だけのとき、その語で BLOCK しない。

        自動で書き込む仕組みは「名前 <noreply@users.noreply.github.com>」のような署名でコミットする。
        前半の「noreply」は人の名前ではないので、照合に入れると「noreply」と書いた文書がすべて P04 になる。
        個人の noreply（<番号>+<名前>）の前半は人を指すので、照合を続ける。
        """
        def commit_as(email):
            env = dict(os.environ, GIT_AUTHOR_NAME="Automation", GIT_AUTHOR_EMAIL=email,
                       GIT_COMMITTER_NAME="Automation", GIT_COMMITTER_EMAIL=email)
            p = subprocess.run(["git", "-C", self.repo.path, "commit", "-q", "--allow-empty", "-m", "auto"],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))

        bot = "noreply@users.noreply.github.com"
        commit_as(bot)
        self.repo.write("docs/review.md",
                        "# 手順\n\n自動のコミットは noreply のアドレス（%s）で記録される。\n" % bot)
        self.repo.stage("docs/review.md")
        code, data = self.repo.run()
        self.assertNotIn("P04", rules(data, "BLOCK"),
                         "noreply の語が個人名として BLOCK された: %s" % data["findings"])

        personal = "12345+merged-reviewer"
        commit_as(personal + "@users.noreply.github.com")
        self.repo.write("docs/notes.md", "# 記録\n\n%s が確認した。\n" % personal)
        self.repo.stage("docs/notes.md")
        code, data = self.repo.run()
        self.assertIn("P04", rules(data, "BLOCK"),
                      "個人の noreply の前半が BLOCK されなかった: %s" % data["findings"])

    def test_person_merged_through_platform_still_blocks(self):
        """コミッターが GitHub でも、同じコミットの著者（人）の名前は照合を続ける。"""
        person = "Merged Reviewer"
        self._commit_through_platform(person, "12345+merged-reviewer@users.noreply.github.com")
        self.repo.write("docs/notes.md", "# 記録\n\n%s が確認した。\n" % person)
        self.repo.stage("docs/notes.md")
        code, data = self.repo.run()
        self.assertIn("P04", rules(data, "BLOCK"),
                      "GitHub 経由でマージした人の名前が BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    def test_personal_address_on_the_platform_domain_still_blocks(self):
        """除外は署名のアドレス 1 つだけ。同じドメインの人のアドレスは P01 のまま。"""
        # このファイル自体が P01 に当たらないよう、アドレスは実行時に組み立てる。
        for local, domain in (("merged.reviewer", "github.com"), ("xnoreply", "github.com"),
                              ("noreply", "github.community")):
            address = "%s@%s" % (local, domain)
            with self.subTest(address=address):
                self.repo.write("docs/contact.md", "# 連絡先\n\n%s\n" % address)
                self.repo.stage("docs/contact.md")
                code, data = self.repo.run()
                self.assertIn("P01", rules(data, "BLOCK"),
                              "人のアドレスが BLOCK されなかった: %s" % data["findings"])

    def test_reason_is_required_for_allowlist_entries(self):
        """理由の無いエントリを許さない（一般的な著者名の一括除外を防ぐ）。"""
        bad = os.path.join(self.repo.path, "bad_policy.json")
        with open(bad, "w", encoding="utf-8") as f:
            json.dump({"organization_accounts": [{"identifier": "someone"}],
                       "anonymized_path_placeholders": ["^<[^>]+>"],
                       "operational_log_paths": ["x"]}, f)
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--policy", bad,
             "--receipt-dir", self.repo.receipts],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 2)
        self.assertIn("理由", p.stderr.decode("utf-8", "replace"))

    # --- 2. 匿名プレースホルダは通り、実在形式の絶対パスは BLOCK ------------
    def test_anonymized_placeholder_path_passes(self):
        self.repo.write(
            "docs/wiring.md",
            "# 配線\n\n生成ファイルの位置: `%s`\n" % windows_user_path("<利用者>"),
        )
        self.repo.stage("docs/wiring.md")
        code, data = self.repo.run()
        self.assertNotIn("L01", rules(data, "BLOCK"),
                         "匿名プレースホルダが BLOCK された: %s" % data["findings"])
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_real_looking_absolute_path_blocks(self):
        self.repo.write(
            "docs/wiring.md",
            "# 配線\n\n生成ファイルの位置: `%s`\n" % windows_user_path("alice"),
        )
        self.repo.stage("docs/wiring.md")
        code, data = self.repo.run()
        self.assertIn("L01", rules(data, "BLOCK"),
                      "実在形式の絶対パスが BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    # --- 2b. 対象が多くても全部を見る・上限を付けたら閉じる側に倒す ------------
    def write_many_with_block_last(self, count):
        for i in range(count):
            self.repo.write("notes/n%04d.md" % i, "# メモ %d\n\n本文。\n" % i)
        # ls-files の並びで最後に来るファイルにだけ BLOCK を置く（先頭だけを見ると素通りする）
        self.repo.write("notes/zz-last.md", "# 配線\n\n位置: `%s`\n" % windows_user_path("alice"))
        self.repo.stage("notes")

    def test_every_file_is_checked_beyond_the_old_cap(self):
        self.write_many_with_block_last(450)
        code, data = self.repo.run()
        self.assertEqual(data["truncated"], 0)
        self.assertIn("L01", rules(data, "BLOCK"), "先頭の一部だけを見て、最後のファイルの BLOCK を見落とした")
        self.assertEqual(code, 1)

    def test_exceeding_an_explicit_cap_fails_closed(self):
        self.write_many_with_block_last(10)
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--scope", "staged", "--json",
             "--policy", POLICY, "--receipt-dir", self.repo.receipts, "--max-files", "5"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 2, p.stderr.decode("utf-8", "replace"))
        self.assertFalse(os.listdir(self.repo.receipts) if os.path.isdir(self.repo.receipts) else [],
                         "上限を超えたのにレシートが出た")

    # --- 3. 会話文脈の規則に例外パスを設けない ----------------------------
    def test_conversational_wording_in_normal_doc_blocks(self):
        self.repo.write("docs/guide.md",
                        "# 手引き\n\n%s の対応で項目を追加した。\n" % conversational_phrase())
        self.repo.stage("docs/guide.md")
        code, data = self.repo.run()
        self.assertIn("C01", rules(data, "BLOCK"),
                      "通常文書の C01 が BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    def test_conversational_wording_blocks_under_every_path(self):
        """調整記録の置き場所にも例外を作らない。追跡しない場所に例外は要らない。"""
        for path in ("docs/guide.md", "docs/codex-briefs/ACTIVE.md", "notes/memo.md"):
            with self.subTest(path=path):
                self.repo.write(
                    path,
                    "# 文書\n\n## %s やらないこと\n\n- 何もしない\n" % conversational_phrase())
                self.repo.stage(path)
                code, data = self.repo.run()
                self.assertIn("C01", rules(data, "BLOCK"),
                              "%s の C01 が BLOCK されなかった: %s" % (path, data["findings"]))
                self.assertEqual(code, 1)

    def test_policy_declares_no_conversational_exemption(self):
        """設定側にも例外が残っていないこと。実装とデータの両方で確認する。"""
        declared = load_policy().get("conversational_rule_exempt_paths") or []
        self.assertEqual(list(declared), [],
                         "会話文脈の例外パスが宣言されている: %s" % declared)

    def test_secret_and_path_rules_still_apply_everywhere(self):
        """例外を外しても、秘密・個人情報・実在パスの検査は当然に続く。"""
        self.repo.write("docs/codex-briefs/ACTIVE.md",
                        "# 文書\n\n- 位置: `%s`\n" % windows_user_path("alice"))
        self.repo.stage("docs/codex-briefs/ACTIVE.md")
        code, data = self.repo.run()
        self.assertIn("L01", rules(data, "BLOCK"),
                      "実在パスが素通りした: %s" % data["findings"])
        self.assertEqual(code, 1)

    # --- 3b. staged では文体の規則を、差分で足した・変えた行だけに掛ける ------
    def _commit_history(self, body: str):
        """既存の履歴の文書を 1 つコミットしておく（3 行: 見出し・空行・本文）。"""
        self.repo.write("docs/history.md", "# 記録\n\n" + body + "\n")
        self.repo.stage("docs/history.md")
        self.repo.commit()

    def _append_history(self, line: str):
        path = os.path.join(self.repo.path, "docs", "history.md")
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
        self.repo.stage("docs/history.md")

    def test_staged_ignores_wording_on_unchanged_lines(self):
        """既存の行の言い回しは、書き足したコミットで問わない（all では従来どおり問う）。"""
        self._commit_history("- 2026-09-01: %sの分を記録した" % conversational_phrase())
        self._append_history("- 2026-09-02: 件数を記録した")
        code, data = self.repo.run()
        self.assertNotIn("C01", rules(data, "BLOCK"),
                         "変えていない行の C01 で止まった: %s" % data["findings"])
        self.assertEqual(code, 0, data["findings"])
        code, data = self.repo.run(scope="all")
        self.assertIn("C01", rules(data, "BLOCK"),
                      "--scope all で既存の行の C01 が出なくなった: %s" % data["findings"])

    def test_staged_blocks_wording_on_added_line(self):
        self._commit_history("- 2026-09-01: 件数を記録した")
        self._append_history("- 2026-09-02: %sの分を記録した" % conversational_phrase())
        code, data = self.repo.run()
        hits = [f for f in data["findings"] if f["rule"] == "C01" and f["severity"] == "BLOCK"]
        self.assertEqual([f["line"] for f in hits], [4],
                         "書き足した行（4 行目）の C01 が BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    def test_staged_still_blocks_secret_on_unchanged_line(self):
        """秘密情報は、変えていない行でも止める（ファイル全体に掛ける）。"""
        self._commit_history("- key: %s" % synthetic_access_key())
        self._append_history("- 2026-09-02: 件数を記録した")
        code, data = self.repo.run()
        self.assertIn("S02", rules(data, "BLOCK"),
                      "変えていない行の秘密情報が素通りした: %s" % data["findings"])
        self.assertEqual(code, 1)

    def test_staged_rename_without_edit_does_not_recheck_wording(self):
        """名前を変えただけ（中身は同じ）のファイルは、足した行が無いので文体の規則を掛けない。"""
        self._commit_history("- 2026-09-01: %sの分を記録した" % conversational_phrase())
        self.repo.git("mv", "docs/history.md", "docs/history_2026.md")
        code, data = self.repo.run()
        self.assertNotIn("C01", rules(data, "BLOCK"),
                         "名前の変更だけで C01 が出た: %s" % data["findings"])
        self.assertEqual(code, 0, data["findings"])

    # --- 4. 運用ログは通り、backups/ の複製本体は BLOCK --------------------
    def test_operational_log_passes(self):
        self.repo.write("backups/BACKUP_LOG.md", "# 運用記録\n\n- 2026-09-02: 対象と戻し方\n")
        self.repo.write("backups/owner-assignment/BACKUP_LOG.md",
                        "# 運用記録（復旧領域別）\n\n- 2026-09-02: 対象と戻し方\n")
        self.repo.stage("backups/BACKUP_LOG.md", "backups/owner-assignment/BACKUP_LOG.md")
        code, data = self.repo.run()
        self.assertNotIn("T05", rules(data, "BLOCK"),
                         "復旧領域ごとの運用ログが BLOCK された: %s" % data["findings"])
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_backup_body_blocks(self):
        self.repo.write("backups/owner-assignment/snapshot.xml", "<meta>合成データ</meta>\n")
        self.repo.stage("backups/owner-assignment/snapshot.xml")
        code, data = self.repo.run()
        self.assertIn("T05", rules(data, "BLOCK"),
                      "バックアップ本体が BLOCK されなかった: %s" % data["findings"])
        self.assertEqual(code, 1)

    # --- 追加: レシートと policy の扱い ------------------------------------
    def test_receipt_goes_to_the_given_directory(self):
        self.repo.write("docs/plain.md", "# 手引き\n\n事実だけを書く。\n")
        self.repo.stage("docs/plain.md")
        code, data = self.repo.run()
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))
        self.assertTrue(data["receipt"], "レシートが発行されていない")
        self.assertTrue(
            os.path.abspath(data["receipt"]).startswith(os.path.abspath(self.repo.receipts)),
            "レシートが指定ディレクトリ外に出た: %s" % data["receipt"],
        )

    def test_receipt_dir_defaults_to_the_policy_declaration(self):
        """場所の正本は policy。検査する側と読む側が別々に決めると食い違う。"""
        self.repo.write("docs/plain.md", "# 手引き\n\n事実だけを書く。\n")
        self.repo.stage("docs/plain.md")
        declared = os.path.join(self.repo.path, "declared-receipts")
        policy = json.loads(io.open(POLICY, encoding="utf-8").read())
        policy["receipt_root"] = declared
        custom = os.path.join(self.repo.path, "policy-with-root.json")
        io.open(custom, "w", encoding="utf-8").write(json.dumps(policy, ensure_ascii=False))
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--policy", custom, "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        data = json.loads(p.stdout.decode("utf-8"))
        self.assertTrue(data["receipt"], "レシートが発行されていない")
        self.assertTrue(
            os.path.abspath(data["receipt"]).startswith(os.path.abspath(declared)),
            "policy の receipt_root が既定として使われていない: %s" % data["receipt"],
        )

    def test_explicit_receipt_dir_still_wins_over_the_policy(self):
        self.repo.write("docs/plain.md", "# 手引き\n\n事実だけを書く。\n")
        self.repo.stage("docs/plain.md")
        declared = os.path.join(self.repo.path, "declared-receipts")
        override = os.path.join(self.repo.path, "override-receipts")
        os.makedirs(override, exist_ok=True)
        policy = json.loads(io.open(POLICY, encoding="utf-8").read())
        policy["receipt_root"] = declared
        custom = os.path.join(self.repo.path, "policy-with-root.json")
        io.open(custom, "w", encoding="utf-8").write(json.dumps(policy, ensure_ascii=False))
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--policy", custom,
             "--receipt-dir", override, "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        data = json.loads(p.stdout.decode("utf-8"))
        self.assertTrue(os.path.abspath(data["receipt"]).startswith(os.path.abspath(override)))
        self.assertFalse(os.path.exists(declared), "policy の場所へも書いてしまっている")

    def test_agent_home_is_rejected_as_receipt_dir(self):
        home_dir = os.path.join(os.path.expanduser("~"), ".claude", "cache", "x")
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--policy", POLICY,
             "--receipt-dir", home_dir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 2)
        self.assertIn("home", p.stderr.decode("utf-8", "replace"))

    def test_generated_paths_stay_under_the_fixture_root(self):
        """生成物が fixture root の外へ出ない。"""
        root = os.path.abspath(self.fixture_root)
        for path in (self.repo.base, self.repo.path, self.repo.receipts):
            self.assertTrue(
                os.path.abspath(path).startswith(root),
                "fixture root の外に作られた: %s (root=%s)" % (path, root),
            )

    def test_cleanup_removes_only_its_own_child(self):
        """後片付けは自分の子だけを消し、fixture root と session ディレクトリを残す。"""
        other = Repo()
        base = other.base
        self.assertTrue(os.path.isdir(base))
        other.close()
        self.assertFalse(os.path.exists(base), "作成した子ディレクトリが残っている: %s" % base)
        self.assertTrue(os.path.isdir(session_dir()), "session ディレクトリまで消している")
        self.assertTrue(os.path.isdir(self.repo.base), "他のテストの子まで消している")

    def test_unwritable_fixture_root_is_reported_with_guidance(self):
        """使えない作成先は、設定すべき内容を示して報告する。"""
        missing = os.path.join(self.repo.base, "no-such-directory")
        env = dict(os.environ)
        env[FIXTURE_ROOT_ENV] = missing
        code = (
            "import sys; sys.path.insert(0, %r); import test_preflight as t;\n"
            "\ntry:\n"
            "    t.resolve_fixture_root()\n"
            "except RuntimeError as e:\n"
            "    print(e); sys.exit(3)\n"
            "sys.exit(0)\n" % os.path.dirname(os.path.abspath(__file__))
        )
        p = subprocess.run([sys.executable, "-c", code], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out = p.stdout.decode("utf-8", "replace")
        self.assertEqual(p.returncode, 3, "使えない作成先が報告されなかった: %s" % out)
        self.assertIn(FIXTURE_ROOT_ENV, out, "設定すべき環境変数が示されていない: %s" % out)
        self.assertIn("--fixture-root", out, "引数の指定方法が示されていない: %s" % out)

    def test_nested_fixture_permission_failure_is_reported_with_guidance(self):
        """root 直下だけ書けても case 用の子を作れない環境を、案内付きで止める。"""
        real_make = make_unique_directory

        def fail_only_nested(parent, prefix):
            if prefix == "preflight-probe-child-":
                raise PermissionError("synthetic nested denial")
            return real_make(parent, prefix)

        root = self.fixture_root
        before = set(os.listdir(root))
        with mock.patch.dict(os.environ, {FIXTURE_ROOT_ENV: root}):
            # ヘルパは fixture_root へ切り出したため、差し替え先もそちら。
            with mock.patch("fixture_root.make_unique_directory",
                            side_effect=fail_only_nested):
                with self.assertRaises(RuntimeError) as raised:
                    resolve_fixture_root()
        message = str(raised.exception)
        self.assertIn(FIXTURE_ROOT_ENV, message)
        self.assertIn("PermissionError", message)
        self.assertEqual(before, set(os.listdir(root)), "失敗した probe が fixture root に残った")

    def test_missing_policy_stops_the_check(self):
        p = subprocess.run(
            [sys.executable, PREFLIGHT, "--repo", self.repo.path,
             "--policy", os.path.join(self.repo.path, "no-such-policy.json"),
             "--receipt-dir", self.repo.receipts],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(p.returncode, 2, "policy が無いのに検査を続行した")

    # --- fetch の credentials は、トークンの直書きとして数えない -----------------
    def test_fetch_credentials_option_passes(self):
        """fetch の credentials は送り方の指定（same-origin・include・omit）で、秘密の値ではない。"""
        self.repo.write("app/api.js", "".join([
            'fetch(url, { method: "POST", ', "credentials", ': "same-origin" });\n',
            "init.", "credentials", " = 'include';\n",
            "const opts = { ", "credentials", ': "omit" };\n',
        ]))
        self.repo.stage("app/api.js")
        code, data = self.repo.run()
        self.assertNotIn("S08", rules(data, "BLOCK"), "fetch の credentials を秘密として止めた")
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_credentials_with_other_values_still_blocks(self):
        """値が送り方の指定でなければ、名前が credentials でも止める。同じ行の別の秘密も止める。"""
        cases = {
            "app/a.js": "const c = { " + "credentials" + ': "' + "q8Zt" * 4 + '" };\n',
            "app/b.js": "fetch(u, { " + "credentials" + ': "same-origin", api' + "Token" + ': "' + "k3Wv" * 4 + '" });\n',
            "app/c.js": "const db" + "Credentials" + ' = "same-origin-' + "x7Pq" * 3 + '";\n',
        }
        for rel, text in cases.items():
            with self.subTest(rel=rel):
                self.repo.write(rel, text)
                self.repo.stage(rel)
        code, data = self.repo.run()
        hits = sorted({f["path"] for f in data["findings"] if f["rule"] == "S08" and f["severity"] == "BLOCK"})
        self.assertEqual(hits, sorted(cases), "止めるべき直書きを通した: %s" % hits)
        self.assertNotEqual(code, 0)

    # --- 組織の設定で許す語（P03 だけ） ---------------------------------------
    def _term_policy(self, entries):
        with open(POLICY, encoding="utf-8") as f:
            policy = json.load(f)
        policy["allowed_terms"] = entries
        path = os.path.join(self.repo.path, "policy-with-terms-%s.json" % uuid.uuid4().hex[:6])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(policy, f, ensure_ascii=False)
        return path

    def test_allowed_term_passes_only_where_policy_lists_it(self):
        """許す語の**仕組み**を検査する。語は合成（「案内係さん」）で、同梱の設定には依存しない。"""
        term = "案内係" + "さん"
        self.repo.write("docs/guide.md", "# 使い方\n\n画面の右上の「%sに聞く」から質問を送る。\n" % term)
        self.repo.stage("docs/guide.md")
        code, data = self.repo.run()
        self.assertIn("P03", rules(data, "BLOCK"), "設定に無い語が通った（仕組みの前提が崩れている）")
        path = self._term_policy([{"term": term, "rules": ["P03"], "reason": "画面の機能の名前で、人を指さない（合成の例）"}])
        code, data = self.repo.run(policy=path)
        self.assertNotIn("P03", rules(data, "BLOCK"), "許した語を止めた")
        self.assertEqual(code, 0, "BLOCK: %s" % rules(data, "BLOCK"))

    def test_allowed_term_does_not_cover_names_around_it(self):
        """許した語を含む長い名前と、同じ行の別の人への言及は、引き続き止める。"""
        term = "案内係" + "さん"
        path = self._term_policy([{"term": term, "rules": ["P03"], "reason": "画面の機能の名前で、人を指さない（合成の例）"}])
        cases = {
            "docs/a.md": "# a\n\n受付" + term + "に聞く。\n",
            "docs/b.md": "# b\n\n" + term + "に聞いてから、" + chr(0x9AD8) + chr(0x6728) + "さんに渡す。\n",
        }
        for rel, text in cases.items():
            self.repo.write(rel, text)
            self.repo.stage(rel)
        code, data = self.repo.run(policy=path)
        hits = sorted({f["path"] for f in data["findings"] if f["rule"] == "P03" and f["severity"] == "BLOCK"})
        self.assertEqual(hits, sorted(cases), "許した語のまわりの人への言及を通した: %s" % hits)

    def test_allowed_term_entries_are_validated(self):
        """理由の無い語・P03 以外の規則を外そうとする語は、検査を起動しない（fail-closed）。"""
        bad_entries = [
            [{"term": "案内係" + "さん", "rules": ["P03"]}],
            [{"term": "案内係" + "さん", "rules": ["S08"], "reason": "秘密の検査を語で外そうとする（合成の例）"}],
            [{"term": "", "rules": ["P03"], "reason": "空の語は何でも通してしまう（合成の例）"}],
            [{"term": "案内係" + "さん", "rules": [], "reason": "規則の指定が無い（合成の例）"}],
            {"term": "案内係" + "さん"},
        ]
        for entries in bad_entries:
            with self.subTest(entries=entries):
                p = subprocess.run(
                    [sys.executable, PREFLIGHT, "--repo", self.repo.path, "--policy", self._term_policy(entries),
                     "--receipt-dir", self.repo.receipts],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(p.returncode, 2, "不正な allowed_terms で検査を続行した")
                self.assertIn("allowed_terms", p.stderr.decode("utf-8", "replace"))

    # --- npm の lockfile の "deprecated" の行だけ P01 を外す（CONVENTIONS の恒久例外 5） ---
    def _third_party_contact(self) -> str:
        """第三者の連絡先の形の合成のアドレス（example.com は P01 の対象外なので、別のドメインを実行時に組み立てる）。"""
        return "maintainer" + chr(64) + "pkg-registry-sample.dev"

    def _lock_entry(self, deprecated: str, extra: str = "") -> str:
        """npm が書く形（2 字下げの JSON）の lockfile。deprecated は 6 行目、extra はその後に続く。"""
        return ('{\n  "packages": {\n    "node_modules/x": {\n      "version": "7.2.3",\n'
                '      "integrity": "sha512-0",\n      "deprecated": "%s"%s\n    }\n  }\n}\n' % (deprecated, extra))

    def test_lockfile_deprecated_line_passes_p01(self):
        """package-lock.json の deprecated の文にある保守者の連絡先は、P01 で止めない。"""
        for rel in ("package-lock.json", "app/npm-shrinkwrap.json"):
            with self.subTest(rel=rel):
                self.repo.write(rel, self._lock_entry("Old versions. Contact %s" % self._third_party_contact()))
                self.repo.stage(rel)
                code, data = self.repo.run()
                self.assertNotIn("P01", rules(data, "BLOCK"), "deprecated の行で止まった: %s" % data["findings"])
                self.assertEqual(code, 0, data["findings"])
                self.repo.git("rm", "-q", "--cached", "--", rel)

    def test_lockfile_other_lines_still_block(self):
        """lockfile でも、deprecated 以外の行のアドレス・秘密情報・実在パスは止める。"""
        extra = ',\n      "author": "%s",\n      "key": "%s",\n      "path": "%s"' % (
            self._third_party_contact(), synthetic_access_key(), windows_user_path("alice"))
        self.repo.write("package-lock.json", self._lock_entry("Contact %s" % self._third_party_contact(), extra))
        self.repo.stage("package-lock.json")
        code, data = self.repo.run()
        blocked = rules(data, "BLOCK")
        for rid in ("P01", "S02", "L01"):
            self.assertIn(rid, blocked, data["findings"])
        p01_lines = [f["line"] for f in data["findings"] if f["rule"] == "P01"]
        self.assertEqual(p01_lines, [7], "P01 は author の行（7 行目）だけに出る: %s" % data["findings"])
        self.assertEqual(code, 1)

    def test_lockfile_still_checks_author_names(self):
        """deprecated の行でも、著者名との一致（P04）は止める。"""
        self.repo.write("package-lock.json", self._lock_entry("Ask %s" % SYNTHETIC_AUTHOR))
        self.repo.stage("package-lock.json")
        code, data = self.repo.run()
        self.assertIn("P04", rules(data, "BLOCK"), data["findings"])
        self.assertEqual(code, 1)

    def test_email_outside_npm_lockfiles_still_blocks(self):
        """npm の lockfile の決まった名前でなければ、deprecated の行でも P01 で止める。"""
        for rel in ("yarn.lock", "docs/package-lock.json.md", "package-lock.json.bak", "notes/package-lock.txt"):
            with self.subTest(rel=rel):
                self.repo.write(rel, self._lock_entry("Contact %s" % self._third_party_contact()))
                self.repo.stage(rel)
                code, data = self.repo.run()
                self.assertIn("P01", rules(data, "BLOCK"), "%s で P01 が素通りした" % rel)
                self.repo.git("rm", "-q", "--cached", "--", rel)

    def test_shared_policy_declares_no_allowed_terms(self):
        """語そのものは組織の設定に置く。公開の既定値には置かない。"""
        declared = load_policy().get("allowed_terms") or []
        self.assertEqual(list(declared), [], "公開の既定値に許す語がある: %s" % declared)


def _take_fixture_root_argument(argv):
    """`--fixture-root <dir>` を取り出して環境変数へ移す（unittest へは渡さない）。"""
    rest, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--fixture-root" and i + 1 < len(argv):
            os.environ[FIXTURE_ROOT_ENV] = argv[i + 1]
            i += 2
            continue
        if a.startswith("--fixture-root="):
            os.environ[FIXTURE_ROOT_ENV] = a.split("=", 1)[1]
            i += 1
            continue
        rest.append(a)
        i += 1
    return rest


if __name__ == "__main__":
    sys.argv = _take_fixture_root_argument(sys.argv)
    unittest.main(verbosity=2)
